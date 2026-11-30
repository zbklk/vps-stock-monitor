#!/bin/sh
# vps-stock-monitor standalone installer
set -eu
umask 077

if [ "$(id -u)" != 0 ]; then
    echo '请使用 root 运行安装脚本。' >&2
    exit 1
fi
if [ ! -f "$0" ] || ! grep -q '^# vps-stock-monitor standalone installer$' "$0"; then
    echo '请先将脚本下载到文件，再执行 sh 文件名。' >&2
    exit 1
fi
if [ ! -d /run/systemd/system ] && { [ ! -x /sbin/openrc-run ] || ! command -v rc-service >/dev/null 2>&1; }; then
    echo '本服务需要 systemd 或 OpenRC。' >&2
    exit 1
fi
stage=$(mktemp -d)
trap 'rm -rf "$stage"' 0
trap 'exit 1' HUP INT TERM

apt_run() {
    deadline=$(($(date +%s) + 180))
    while :; do
        if LC_ALL=C DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=12 "$@" >"$stage/apt.log" 2>&1; then
            return 0
        fi
        if ! grep -Eq 'Could not get lock|Unable to acquire .*lock|Unable to lock directory' "$stage/apt.log" || [ "$(date +%s)" -ge "$deadline" ]; then
            cat "$stage/apt.log" >&2
            return 1
        fi
        echo '系统包管理器正在使用，稍后重试…'
        sleep 4
    done
}
python_ok() {
    [ -x /usr/bin/python3 ] && /usr/bin/python3 -c 'import ssl, sqlite3, sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null
}
if ! python_ok || [ ! -s /etc/ssl/certs/ca-certificates.crt ]; then
    echo '正在安装 Python 3 和 HTTPS CA 证书…'
    if command -v apk >/dev/null 2>&1; then
        apk add --no-cache python3 ca-certificates
    elif command -v apt-get >/dev/null 2>&1; then
        apt_run update
        apt_run install -y --no-install-recommends python3 ca-certificates
    else
        echo '未找到受支持的包管理器。' >&2
        exit 1
    fi
fi
if ! python_ok; then
    echo '需要 Python 3.9 或以上版本及 sqlite3、ssl 模块。' >&2
    exit 1
fi

cat >"$stage/stocklib.py" <<'__VPS_STOCK_FILE_0__'
"""StockPing and Telegram clients, configuration and display formatting."""

import gzip
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from urllib import error, parse, request

VERSION = "1.0.0"
API = "https://stockping.meowvps.com"
INSTALL_URL = "https://raw.githubusercontent.com/zbklk/vps-stock-monitor/main/install.sh"
ETC = Path("/etc/vps-stock-monitor")
DATA = Path("/var/lib/vps-stock-monitor")
DB = DATA / "stock.sqlite3"
BACKUPS = Path("/var/backups/vps-stock-monitor")
CN_TIME = timezone(timedelta(hours=8))
REGIONS = {
    "日本": ("日本", "东京", "東京", "大阪", "名古屋", "福冈", "Japan", "Tokyo", "Osaka", "Nagoya", "Fukuoka", "JP", "JPN", "TYO", "NRT", "HND", "KIX", "OSA"),
    "香港": ("香港", "Hong Kong", "Hongkong", "HKG", "HK"),
    "新加坡": ("新加坡", "狮城", "獅城", "Singapore", "SGP", "SIN", "SG"),
    "韩国": ("韩国", "韓國", "首尔", "首爾", "仁川", "釜山", "Korea", "Seoul", "Incheon", "Busan", "ICN", "SEL", "KOR", "KR"),
    "澳门": ("澳门", "澳門", "Macau", "Macao", "MFM", "MAC", "MO"),
}
DEFAULT = {"merchants": [], "regions": list(REGIONS), "keywords": []}
PRESETS = ["CN2 GIA", "CMIN2", "9929", "三网优化", "三網優化", "双ISP", "雙ISP", "家宽", "家寬", "双程优化", "雙程優化"]
EMPTY_TG = {"token": "", "chat_id": ""}
TOKEN_RE = re.compile(r"[0-9]{4,20}:[A-Za-z0-9_-]{20,150}")


class ServiceError(Exception):
    def __init__(self, message, retry_after=0, status=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = request.build_opener(NoRedirect)


def https(req, timeout, name):
    try:
        return OPENER.open(req, timeout=timeout)
    except error.HTTPError as exc:
        wait = exc.headers.get("Retry-After", "0")
        detail = ""
        try:
            data = json.loads(exc.read(4096))
            if name == "Telegram":
                wait = data.get("parameters", {}).get("retry_after", wait)
                detail = str(data.get("description", ""))[:180]
                detail = TOKEN_RE.sub("[已隐藏]", detail)
        except (OSError, HTTPException, ValueError, AttributeError):
            pass
        finally:
            exc.close()
        delay = int(wait) if str(wait).isdigit() else 0
        raise ServiceError(f"{name} HTTP {exc.code} {detail}".strip(), delay, exc.code) from None
    except (OSError, HTTPException, ValueError) as exc:
        # URLError and the original request URL can contain the bot token.
        raise ServiceError(f"{name} 连接失败（{type(exc).__name__}）") from None


def api_open(path, params=None, timeout=30, sse=False):
    query = parse.urlencode(params or {})
    headers = {"User-Agent": f"vps-stock-monitor/{VERSION}",
               "Accept": "text/event-stream" if sse else "application/json"}
    if not sse:
        headers["Accept-Encoding"] = "gzip"
    req = request.Request(API + path + ("?" + query if query else ""), headers=headers)
    return https(req, timeout, "StockPing")


def api(path, params=None, timeout=30):
    with api_open(path, params, timeout) as response:
        raw = response.read()
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("StockPing 返回格式有变")
    return result


def bot(token, method, payload=None, timeout=18):
    if not TOKEN_RE.fullmatch(token):
        raise ValueError("Bot Token 格式有误")
    req = request.Request("https://api.telegram.org/bot" + token + "/" + method,
                          data=json.dumps(payload or {}).encode(),
                          headers={"Content-Type": "application/json", "User-Agent": f"vps-stock-monitor/{VERSION}"})
    with https(req, timeout, "Telegram") as response:
        result = json.load(response)
    if not result.get("ok"):
        raise ServiceError("Telegram 未确认请求")
    return result["result"]


def send(tg, message):
    return bot(tg["token"], "sendMessage", {"chat_id": tg["chat_id"], "text": message[:3900],
                                           "link_preview_options": {"is_disabled": True}})


def validate_filters(value):
    if not isinstance(value, dict) or not all(key in value for key in DEFAULT):
        raise ValueError("筛选配置缺少商家、地区或关键词")
    result = {}
    for key in DEFAULT:
        items = value[key]
        if not isinstance(items, list) or len(items) > 150 or any(
            not isinstance(v, str) or not v.strip() or len(v) > 100 or not v.isprintable() for v in items
        ):
            raise ValueError(f"筛选配置 {key} 格式不正确")
        result[key] = list(dict.fromkeys(v.strip() for v in items))
    return result


def validate_tg(value):
    if not isinstance(value, dict):
        raise ValueError("Telegram 配置格式有误")
    token, chat = value.get("token"), value.get("chat_id")
    if token == "" and chat == "":
        return dict(EMPTY_TG)
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise ValueError("Bot Token 格式有误")
    if not isinstance(chat, str) or not re.fullmatch(r"-?[1-9]\d{0,18}", chat):
        raise ValueError("Chat ID 应为整数")
    return {"token": token, "chat_id": chat}


def settings():
    return validate_filters(json.loads((ETC / "filters.json").read_text("utf-8")))


def telegram():
    return validate_tg(json.loads((ETC / "telegram.json").read_text("utf-8")))


def write_json(path, value, mode=0o640):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            if hasattr(os, "fchown"):
                os.fchown(f.fileno(), -1, path.parent.stat().st_gid)
                os.fchmod(f.fileno(), mode)
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def clean(value, limit=180):
    if value is None:
        return ""
    return "".join(c if c.isprintable() else " " for c in str(value)).strip()[:limit]


def normalized(value):
    return unicodedata.normalize("NFKC", str(value)).casefold()


def compact(value):
    return re.sub(r"[\s._/-]+", "", normalized(value))


def region_match(term, hay):
    aliases = REGIONS.get(term, (term,))
    for alias in aliases:
        if alias.isascii() and alias.isalpha() and len(alias) <= 3:
            if re.search(r"(?<![a-z])" + alias.lower() + r"(?![a-z])", hay):
                return True
        elif normalized(alias) in hay:
            return True
    return False


def location_text(p):
    return normalized(" ".join(clean(p.get(k)) for k in ("name", "line", "region", "location", "country")))


def matches(p, cfg):
    merchants = cfg["merchants"]
    if merchants and normalized(p.get("merchant", "")) not in {normalized(m) for m in merchants}:
        return False
    hay = location_text(p)
    if cfg["regions"] and not any(region_match(r, hay) for r in cfg["regions"]):
        return False
    keywords = cfg["keywords"]
    hay = compact(hay + " " + clean(p.get("spec_text")))
    return not keywords or any(compact(k) and compact(k) in hay for k in keywords)


def available(p):
    # StockPing's in_stock=true also includes preorder.
    return p.get("status") == "in_stock" and p.get("in_stock") is not False


def when(value):
    try:
        if isinstance(value, (float, int)):
            dt = datetime.fromtimestamp(value, CN_TIME)
        else:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=CN_TIME)
        return dt.astimezone(CN_TIME).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return "未提供"


def price(p):
    value = p.get("price") or {}
    if not isinstance(value, dict):
        return "待官网核实"
    if value.get("text"):
        return clean(value["text"])
    if value.get("amount") is None or not value.get("currency"):
        return "待官网核实"
    cycles = {"hour": "小时", "month": "月", "quarter": "季", "semiannual": "半年", "year": "年",
              "biennial": "两年", "triennial": "三年", "onetime": "一次性"}
    cycle = cycles.get(value.get("cycle"), clean(value.get("cycle")))
    return f"{clean(value['amount'])} {clean(value['currency'])}" + ("/" + cycle if cycle else "")


def product_url(p):
    url = str(p.get("url") or "")
    try:
        parsed = parse.urlsplit(url)
        if parsed.scheme in ("https", "http") and parsed.hostname and not parsed.username and not parsed.password:
            if len(url) <= 1024 and all(c.isprintable() and not c.isspace() for c in url):
                return url
    except ValueError:
        pass
    return ""


def alert(e):
    p = e["product"]
    regions = "、".join(r for r in REGIONS if region_match(r, location_text(p)))
    line = clean(p.get("line"))
    parts = ["🟢 VPS 补货提醒", clean(p.get("merchant_name") or p.get("merchant")) + " · " + clean(p.get("name"))]
    if regions:
        parts.append("地区　" + regions)
    if line:
        parts.append(("产品线编号　" if line.isdigit() else "产品线　") + line)
    if p.get("spec_text"):
        parts.append("配置　" + clean(p["spec_text"]))
    parts.extend(["页面标价　" + price(p), "库存　有货" + (f"（{p['stock_qty']} 台）" if isinstance(p.get("stock_qty"), int) else ""),
                  "补货时间　" + when(e.get("ts")) + "（北京时间）"])
    if product_url(p):
        parts.append("商家页面　" + product_url(p))
    return "\n".join(parts)


def stock_list(cfg, merchant=None, limit=30, char_limit=None):
    if merchant:
        cfg = dict(cfg, merchants=[merchant])
    params = {"status": "in_stock"}
    if cfg["merchants"]:
        params["merchant"] = ",".join(cfg["merchants"])
    products = api("/v1/products", params)["products"]
    items = [p for p in products if available(p) and matches(p, cfg)]
    lines = [f"符合条件的现货共 {len(items)} 款（StockPing 快照）"]
    shown = 0
    for p in items[:limit]:
        label = clean(p.get("merchant_name") or p.get("merchant")) + " · " + clean(p.get("name"))
        entry = f"{label}　{price(p)}\n  最近检查 {when(p.get('last_checked'))}（北京时间）"
        if product_url(p):
            entry += "\n  " + product_url(p)
        if char_limit and sum(map(len, lines)) + len(entry) + len(lines) + 100 > char_limit:
            break
        lines.append(entry)
        shown += 1
    if len(items) > shown:
        lines.append(f"已显示前 {shown} 款，可缩小筛选范围。")
    return "\n".join(lines)


def readonly_db():
    return sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
__VPS_STOCK_FILE_0__

cat >"$stage/stockd.py" <<'__VPS_STOCK_FILE_1__'
"""Read the StockPing event stream and deliver matching restocks."""

import json
import logging
import os
import signal
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime
from logging.handlers import RotatingFileHandler
from urllib.parse import quote

import stocklib as lib

STOP = threading.Event()
PAGE = 500
LOG = logging.getLogger("stock")
FEED_ERRORS = (OSError, EOFError, lib.HTTPException, ValueError, KeyError, TypeError, lib.ServiceError)


def init_db(db):
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS restocks(
            seq INTEGER PRIMARY KEY, product_id TEXT NOT NULL, event TEXT NOT NULL,
            state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0,
            recorded INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS by_queue ON restocks(state, retry_at, seq);
        CREATE INDEX IF NOT EXISTS by_product ON restocks(product_id, state);
    """)


def meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def put(db, key, value):
    db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, str(value)))


def contact(db, mode):
    with db:
        put(db, "mode", mode)
        put(db, "contact", int(time.time()))


def sequence(n):
    if type(n) is not int or n < 0:
        raise ValueError("StockPing 事件游标无效")
    return n


def ingest(db, events, next_seq=None):
    """Persist cursor, restock history and delivery decision in one transaction."""
    if not isinstance(events, list):
        raise ValueError("StockPing 事件列表无效")
    cfg, tg = lib.settings(), lib.telegram()
    with db:
        cursor = int(meta(db, "cursor", 0))
        for e in sorted(events, key=lambda event: sequence(event["seq"])):
            seq = e["seq"]
            if seq <= cursor:
                continue
            kind = e["type"]
            pid = e.get("id") or (e.get("product") or {}).get("id")
            if kind in ("restock", "soldout") and (not isinstance(pid, str) or not pid):
                raise ValueError("StockPing 事件缺少产品 ID")
            if kind in ("soldout", "restock"):
                state = "已售罄" if kind == "soldout" else "被新补货替代"
                db.execute("UPDATE restocks SET state=? WHERE product_id=? AND state='待发送'", (state, pid))
            if kind == "restock":
                p = e["product"]
                if not isinstance(p, dict) or not p.get("merchant") or not p.get("name"):
                    raise ValueError("StockPing 补货事件缺少商品资料")
                if lib.matches(p, cfg):
                    state = "待发送" if tg["token"] else "未配置通知"
                    if not lib.available(p):
                        state = {"preorder": "仅预订", "sold_out": "已售罄"}.get(p.get("status"), "库存待确认")
                    db.execute("INSERT INTO restocks(seq,product_id,event,state,recorded) VALUES(?,?,?,?,?)",
                               (seq, pid, json.dumps(dict(e, id=pid), ensure_ascii=False), state, int(time.time())))
            cursor = seq
        if next_seq is not None:
            cursor = max(cursor, sequence(next_seq))
        put(db, "cursor", cursor)


def poll(db, wait):
    params = {"since": int(meta(db, "cursor")), "limit": PAGE, "wait": wait}
    result = lib.api("/v1/events", params, timeout=wait + 18)
    ingest(db, result["events"], sequence(result["next"]))
    contact(db, "长轮询" if wait else "断线补录")
    if result["events"] and int(meta(db, "cursor")) <= params["since"]:
        raise ValueError("StockPing 重复返回旧事件，稍后重试")
    return len(result["events"])


def read_sse(response, on_event, on_heartbeat):
    chunks = []
    size = 0
    for raw in response:
        if STOP.is_set():
            return
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if chunks:
                on_event(json.loads("\n".join(chunks)))
            chunks, size = [], 0
        elif line.startswith(":"):
            on_heartbeat()
        elif line.partition(":")[0] == "data":
            value = line.partition(":")[2].removeprefix(" ")
            size += len(value)
            if size > 1024 * 1024:
                raise ValueError("StockPing 单条事件过大")
            chunks.append(value)
        # A standalone "id:" frame is the server's starting point, not an event.
    if not STOP.is_set():
        raise lib.ServiceError("StockPing 主动关闭了 SSE")


def stream(db):
    with lib.api_open("/v1/stream", {"since": meta(db, "cursor")}, 55, sse=True) as response:
        if response.headers.get_content_type() != "text/event-stream":
            raise lib.ServiceError("StockPing 未返回 SSE 数据流")
        contact(db, "SSE")
        LOG.info("SSE 已连接，从序号 %s 续传", meta(db, "cursor"))
        def receive(e):
            ingest(db, [e])
            contact(db, "SSE")
        read_sse(response, receive, lambda: contact(db, "SSE"))


def feed(db):
    next_stream = 0.0
    backoff = 2
    while not STOP.is_set():
        try:
            if meta(db, "cursor") is None:
                seq = sequence(lib.api("/v1/events", {"limit": 1})["next"])
                with db:
                    put(db, "cursor", seq)
                LOG.info("初次启动，从当前序号 %d 开始", seq)
            if time.monotonic() < next_stream:
                poll(db, 30)
                backoff = 2
                continue
            while not STOP.is_set() and poll(db, 0) == PAGE:
                pass
            if STOP.is_set():
                break
            try:
                stream(db)
            except FEED_ERRORS as exc:
                next_stream = time.monotonic() + 120
                LOG.warning("SSE 中断，改用长轮询：%s", exc)
                if getattr(exc, "retry_after", 0):
                    STOP.wait(exc.retry_after)
            backoff = 2
        except FEED_ERRORS as exc:
            with db:
                put(db, "mode", "连接重试")
            delay = max(backoff, getattr(exc, "retry_after", 0))
            LOG.warning("库存同步失败，%d 秒后重试：%s", delay, exc)
            STOP.wait(delay)
            backoff = min(backoff * 2, 120)


def status(db):
    stamp = meta(db, "contact")
    count = db.execute("SELECT count(*) FROM restocks WHERE state='待发送'").fetchone()[0]
    return "\n".join([f"VPS Stock Monitor {lib.VERSION}", "库存连接　" + meta(db, "mode", "等待首次连接"),
                      "最近通讯　" + (lib.when(int(stamp)) + "（北京时间）" if stamp else "暂无"),
                      "已处理序号　" + meta(db, "cursor", "暂无"), f"待发通知　{count}"])


def live_event(e, attempts):
    """Recheck older or retried alerts against the current product."""
    try:
        stamp = datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, ValueError):
        stamp = 0
    if not attempts and time.time() - stamp <= 120:
        return e
    pid = e["id"]
    try:
        result = lib.api("/v1/products/" + quote(pid, safe=""))
    except lib.ServiceError as exc:
        if exc.status == 404:
            return None
        raise
    p = result.get("product", result)
    if p.get("id") != pid:
        raise ValueError("单品接口产品 ID 不一致")
    if not lib.available(p):
        return None
    last = p.get("last_change")
    if last and stamp and datetime.fromisoformat(last.replace("Z", "+00:00")).timestamp() > stamp:
        return None
    return dict(e, product=p)


def finish_delivery(db, seq, state):
    with db:
        db.execute("UPDATE restocks SET state=? WHERE seq=? AND state='待发送'", (state, seq))


def deliver_one(db):
    row = db.execute("SELECT seq,event,attempts FROM restocks WHERE state='待发送' AND retry_at<=? ORDER BY seq LIMIT 1",
                     (int(time.time()),)).fetchone()
    if not row:
        return False
    seq, raw, attempts = row
    e = json.loads(raw)
    try:
        tg = lib.telegram()
        if not tg["token"] or not lib.matches(e["product"], lib.settings()):
            finish_delivery(db, seq, "设置已变更")
            return True
        event = live_event(e, attempts)
        if event is None:
            finish_delivery(db, seq, "现货已变更")
            return True
        if db.execute("SELECT state FROM restocks WHERE seq=?", (seq,)).fetchone()[0] != "待发送":
            return True
        lib.send(tg, lib.alert(event))
        finish_delivery(db, seq, "已发送")
        LOG.info("已推送补货 #%d %s", seq, lib.clean(e["product"].get("name")))
    except FEED_ERRORS as exc:
        wait = getattr(exc, "retry_after", 0)
        delay = max(min(300, 4 * (2 ** min(attempts, 7))), wait)
        with db:
            db.execute("UPDATE restocks SET attempts=attempts+1,retry_at=? WHERE seq=? AND state='待发送'",
                       (int(time.time()) + delay, seq))
        LOG.warning("通知 #%d 延迟 %d 秒重试：%s", seq, delay, exc)
        if wait:
            STOP.wait(wait)
    return True


def delivery(db):
    prune_at = 0.0
    while not STOP.is_set():
        if time.monotonic() >= prune_at:
            with db:
                db.execute("DELETE FROM restocks WHERE state!='待发送' AND recorded<?", (int(time.time()) - 90 * 86400,))
            prune_at = time.monotonic() + 86400
        sent = deliver_one(db)
        STOP.wait(1.1 if sent else 1)


HELP = "/stock　查看符合筛选条件的现货\n/dmit　查看 DMIT 现货（沿用地区和线路筛选）\n/status　查看监控状态"


def handle_command(db, tg, msg):
    chat = msg.get("chat") or {}
    if chat.get("type") != "private" or str(chat.get("id")) != tg["chat_id"]:
        return
    if time.time() - msg.get("date", 0) > 180:
        return
    parts = str(msg.get("text", "")).split(maxsplit=1)
    cmd = parts[0].split("@", 1)[0].lower() if parts else ""
    if cmd in ("/stock", "/dmit"):
        try:
            reply = lib.stock_list(lib.settings(), "dmit" if cmd == "/dmit" else None, limit=12, char_limit=3600)
        except FEED_ERRORS:
            reply = "StockPing 库存查询暂时失败，请稍后重试。"
    elif cmd == "/status":
        reply = status(db)
    elif cmd in ("/start", "/help"):
        reply = HELP
    else:
        return
    lib.send(tg, reply)


def commands(db):
    backoff = 5
    while not STOP.is_set():
        tg = lib.telegram()
        if not tg["token"] or tg["chat_id"].startswith("-"):
            STOP.wait(4)
            continue
        key = "tg_offset_" + tg["token"].split(":", 1)[0]
        try:
            updates = lib.bot(tg["token"], "getUpdates", {"offset": int(meta(db, key, 0)), "timeout": 15,
                                                         "allowed_updates": ["message"]}, timeout=25)
            for update in updates:
                handle_command(db, tg, update.get("message") or {})
                with db:
                    put(db, key, update["update_id"] + 1)
            backoff = 5
        except FEED_ERRORS as exc:
            LOG.warning("机器人指令暂不可用：%s", exc)
            STOP.wait(max(backoff, getattr(exc, "retry_after", 0)))
            backoff = min(backoff * 2, 120)


def worker(fn):
    while not STOP.is_set():
        try:
            with closing(sqlite3.connect(lib.DB, timeout=15)) as db:
                fn(db)
        except Exception as exc:
            LOG.error("后台任务 %s 发生错误（%s），稍后恢复", fn.__name__, type(exc).__name__)
            STOP.wait(5)


def main():
    import fcntl
    os.umask(0o027)
    handlers = None
    if os.environ.get("VSM_LOG_TO_FILE") == "1":
        handlers = [RotatingFileHandler("/var/log/vps-stock-monitor/service.log", maxBytes=1024 * 1024,
                                       backupCount=2, encoding="utf-8")]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    with (lib.DATA / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("监控进程已在运行")
        with closing(sqlite3.connect(lib.DB, timeout=15)) as db:
            init_db(db)
            with db:
                put(db, "mode", "正在连接")
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: STOP.set())
        for fn in (feed, delivery, commands):
            threading.Thread(target=worker, args=(fn,), daemon=True, name=fn.__name__).start()
        LOG.info("VPS Stock Monitor %s 启动", lib.VERSION)
        STOP.wait()


if __name__ == "__main__":
    main()
__VPS_STOCK_FILE_1__

cat >"$stage/stockctl.py" <<'__VPS_STOCK_FILE_2__'
#!/usr/bin/python3
"""Chinese terminal menu for vps-stock-monitor."""

import getpass
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib import request

import stockd
import stocklib as lib

NAME = "vps-stock-monitor"
BASE = Path("/opt") / NAME
ENTRY = Path("/usr/local/bin/stock")
UNIT = Path("/etc/systemd/system") / (NAME + ".service")
RC = Path("/etc/init.d") / NAME
LOGDIR = Path("/var/log") / NAME
ADMIN_ERRORS = stockd.FEED_ERRORS + (sqlite3.Error, subprocess.CalledProcessError)


def systemd():
    return Path("/run/systemd/system").is_dir() and shutil.which("systemctl") is not None


def service(action, quiet=False, check=True):
    if systemd():
        argv = ["systemctl", action, NAME + ".service"]
    else:
        argv = ["rc-service", NAME, "status" if action == "is-active" else action]
    return subprocess.run(argv, check=check, stdout=subprocess.DEVNULL if quiet else None,
                          stderr=subprocess.DEVNULL if quiet else None).returncode


def active():
    return service("is-active", quiet=True, check=False) == 0


def config_init():
    for name, default in (("filters.json", lib.DEFAULT), ("telegram.json", lib.EMPTY_TG)):
        path = lib.ETC / name
        if not path.exists():
            lib.write_json(path, default)
    lib.settings()
    lib.telegram()


def setup_telegram():
    previous = lib.telegram()
    token = getpass.getpass("BotFather 提供的 Bot Token（输入隐藏，回车沿用原值）：").strip() or previous["token"]
    profile = lib.bot(token, "getMe")
    print(f"已连接 @{profile['username']}。先在 Telegram 打开这个机器人。")
    chat = input("输入数字 Chat ID，或回车用私人对话自动绑定：").strip()
    paused = False
    try:
        if not chat:
            if previous["token"] == token and previous["chat_id"] and active():
                service("stop")
                paused = True
            challenge = secrets.token_hex(6)
            print("打开以下链接，在 Telegram 中按「开始 / START」\n"
                  f"https://t.me/{profile['username']}?start={challenge}")
            input("完成后回终端按回车：")
            offset = 0
            deadline = time.monotonic() + 65
            while not chat and time.monotonic() < deadline:
                updates = lib.bot(token, "getUpdates", {"timeout": 8, "offset": offset, "allowed_updates": ["message"]})
                for item in updates:
                    offset = item["update_id"] + 1
                    msg = item.get("message") or {}
                    target = msg.get("chat") or {}
                    if target.get("type") == "private" and msg.get("text") == "/start " + challenge:
                        chat = str(target["id"])
                        break
            if not chat:
                raise ValueError("未收到绑定消息。请用专用机器人重试，或手动输入 Chat ID")
        value = lib.validate_tg({"token": token, "chat_id": chat})
        lib.bot(token, "getChat", {"chat_id": chat})
        lib.write_json(lib.ETC / "telegram.json", value)
        print(f"已保存，接收聊天 {chat}。菜单 8 可发送测试消息。")
    finally:
        if paused:
            service("start")


def edit_filter(key):
    cfg = lib.settings()
    label = {"merchants": "商家", "regions": "地区", "keywords": "线路或关键词"}[key]
    if key == "merchants":
        try:
            rows = lib.api("/v1/merchants")["merchants"]
            print("商家 ID 与名称")
            for m in rows:
                print(f"  {lib.clean(m['id']):15} {lib.clean(m['name'])}（{'在线' if m.get('online') else '离线或未知'}）")
        except (OSError, ValueError, KeyError, lib.ServiceError) as exc:
            print("暂时无法获取商家列表，仍可输入已知 ID。", exc)
    elif key == "regions":
        print("内置地区采用中英文及机房代码匹配：" + "、".join(lib.REGIONS))
        print("也可以输入自定义地名或机房代码。输入「推荐」恢复以上五个地区。")
    else:
        print("输入「推荐」启用线路关键词：" + "、".join(lib.PRESETS))
        print("部分商家只提供产品线编号。留空限制（输入 *）可收全所选地区。")
    print(f"当前{label}：" + ("、".join(cfg[key]) or "不限"))
    raw = input("输入新值，用逗号分隔；* 表示不限，回车保持原设置：").strip()
    if not raw:
        return
    if raw in ("*", "全部", "不限"):
        values = []
    elif raw == "推荐" and key in ("regions", "keywords"):
        values = list(lib.REGIONS if key == "regions" else lib.PRESETS)
    else:
        values = [s.strip() for s in re.split("[,，、]", raw) if s.strip()]
    if key == "merchants":
        values = [s.lower() for s in values]
        if any(not re.fullmatch(r"[a-z0-9_-]+", s) for s in values):
            raise ValueError("请输入列表中的商家 ID，例如 dmit,greencloud")
    cfg[key] = values
    lib.write_json(lib.ETC / "filters.json", lib.validate_filters(cfg))
    print("已保存，后续事件按新条件筛选。")


def show_status():
    print("后台服务　" + ("运行中" if active() else "已停止"))
    print("Telegram　" + ("已配置" if lib.telegram()["token"] else "待配置（菜单 2）"))
    cfg = lib.settings()
    for label, key in (("商家", "merchants"), ("地区", "regions"), ("关键词", "keywords")):
        print(label + "　" + ("、".join(cfg[key]) or "不限"))
    if lib.DB.exists():
        with closing(lib.readonly_db()) as db:
            print(stockd.status(db))


def history():
    if not lib.DB.exists():
        print("尚无本地补货记录。")
        return
    with closing(lib.readonly_db()) as db:
        rows = db.execute("SELECT event,state FROM restocks ORDER BY seq DESC LIMIT 40").fetchall()
    if not rows:
        print("尚无符合筛选条件的补货记录。")
    for raw, state in rows:
        e = json.loads(raw)
        p = e["product"]
        print(f"{lib.when(e.get('ts'))}　{state}　{lib.clean(p.get('merchant_name'))} · {lib.clean(p.get('name'))}　{lib.price(p)}")


def test_notification():
    tg = lib.telegram()
    if not tg["token"]:
        raise ValueError("请先在菜单 2 设置 Telegram")
    lib.send(tg, "✅ VPS Stock Monitor 测试消息\n这台 VPS 已能向本聊天发送补货提醒。")
    print("Telegram 已确认发送。")


def show_stock():
    print(lib.stock_list(lib.settings(), limit=sys.maxsize))


def show_logs():
    cmd = ["journalctl", "-u", NAME, "-n", "60", "-f"] if systemd() else ["tail", "-n", "60", "-F", str(LOGDIR / "service.log")]
    try:
        subprocess.run(cmd, check=False)
    except KeyboardInterrupt:
        pass


def doctor():
    merchants = lib.api("/v1/merchants")["merchants"]
    next_seq = stockd.sequence(lib.api("/v1/events", {"limit": 1})["next"])
    print(f"StockPing HTTPS 正常，监控 {len(merchants)} 家商家，最新序号 {next_seq}。")
    with lib.api_open("/v1/stream", {"since": next_seq}, 22, sse=True) as r:
        if r.headers.get_content_type() != "text/event-stream" or not r.readline(8192):
            raise ValueError("SSE 未返回有效数据流")
    print("StockPing SSE 已建立。")
    tg = lib.telegram()
    if tg["token"]:
        print("Telegram HTTPS 正常，机器人 @" + lib.bot(tg["token"], "getMe")["username"])
    else:
        print("Telegram 等待配置。")


def backup():
    lib.BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    filename = NAME + "-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2) + ".json"
    path = lib.BACKUPS / filename
    lib.write_json(path, {"format": 1, "filters": lib.settings(), "telegram": lib.telegram()}, 0o600)
    print(f"已备份到 {path}（含 Bot Token，仅 root 可读）。")
    return path


def restore(path=None):
    files = sorted(lib.BACKUPS.glob(NAME + "-*.json"), reverse=True)
    if path is None:
        for i, f in enumerate(files[:12], 1):
            print(f"{i}. {f.name}")
        s = input("选择备份编号或输入备份文件完整路径，回车取消：").strip()
        if not s:
            return
        path = files[int(s)-1] if s.isdigit() and 1 <= int(s) <= min(12, len(files)) else Path(s)
    path = Path(path)
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("备份文件过大")
    data = json.loads(path.read_text("utf-8"))
    if not isinstance(data, dict) or data.get("format") != 1:
        raise ValueError("备份格式不正确")
    cfg, tg = lib.validate_filters(data.get("filters")), lib.validate_tg(data.get("telegram"))
    if input(f"将用 {path.name} 恢复配置。输入 RESTORE 继续：").strip() != "RESTORE":
        return
    old_cfg, old_tg = lib.settings(), lib.telegram()
    backup()
    running = active()
    if running:
        service("stop")
    try:
        lib.write_json(lib.ETC / "filters.json", cfg)
        lib.write_json(lib.ETC / "telegram.json", tg)
    except BaseException:
        lib.write_json(lib.ETC / "filters.json", old_cfg)
        lib.write_json(lib.ETC / "telegram.json", old_tg)
        raise
    finally:
        if running:
            service("start")
    print("已恢复配置。")


def backup_menu():
    choice = input("1. 备份配置　2. 恢复配置　回车返回：").strip()
    if choice == "1":
        backup()
    elif choice == "2":
        restore()


def update():
    print("正在从 zbklk/vps-stock-monitor 的 main 分支下载…")
    with tempfile.TemporaryDirectory(prefix="vps-stock-") as temp:
        target = Path(temp) / "install.sh"
        with lib.https(request.Request(lib.INSTALL_URL), 40, "GitHub") as response:
            raw = response.read(2 * 1024 * 1024)
        if len(raw) >= 2 * 1024 * 1024 or not raw.startswith(b"#!/bin/sh\n# vps-stock-monitor standalone installer\n"):
            raise ValueError("下载内容不是本项目的安装脚本")
        target.write_bytes(raw)
        subprocess.run(["/bin/sh", str(target)], check=True)


def reinstall():
    target = BASE / "current" / "install.sh"
    subprocess.run(["/bin/sh", str(target)], check=True)


def uninstall():
    if input("将停止服务并卸载程序。输入 UNINSTALL 继续：").strip() != "UNINSTALL":
        return
    purge = input("回车保留配置和历史；输入 PURGE 同时删除本机配置、数据库和日志：").strip() == "PURGE"
    if not (BASE / ".managed").is_file():
        raise ValueError("未找到本项目的安装标记")
    if active():
        service("stop")
    if systemd():
        subprocess.run(["systemctl", "disable", NAME + ".service"], check=True)
        UNIT.unlink(missing_ok=True)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
    else:
        subprocess.run(["rc-update", "del", NAME, "default"], check=False)
        RC.unlink(missing_ok=True)
    if ENTRY.is_symlink() and os.readlink(ENTRY) == str(BASE / "current/stockctl.py"):
        ENTRY.unlink()
    shutil.rmtree(BASE)
    if purge:
        for path in (lib.ETC, lib.DATA, LOGDIR):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
    print("卸载完成。已有手工备份保存在 " + str(lib.BACKUPS))


MENU = [
    ("安装或修复监控服务", reinstall), ("设置 Telegram Bot", setup_telegram),
    ("设置监控商家", lambda: edit_filter("merchants")), ("设置监控地区", lambda: edit_filter("regions")),
    ("设置线路及关键词", lambda: edit_filter("keywords")), ("查看当前有货产品", show_stock),
    ("查看历史补货记录", history), ("发送测试通知", test_notification),
    ("启动监控服务", lambda: service("start")), ("停止监控服务", lambda: service("stop")),
    ("重启监控服务", lambda: service("restart")), ("查看运行状态", show_status),
    ("查看实时日志", show_logs), ("在线更新监控程序", update),
    ("备份或恢复配置", backup_menu), ("卸载监控程序", uninstall),
]


def main(args):
    if args == ["--version"]:
        print(lib.VERSION)
        return 0
    if os.geteuid() != 0:
        raise SystemExit("请用 root 运行，或执行 sudo stock")
    choices = {"status": show_status, "list": show_stock, "history": history, "logs": show_logs,
               "test": test_notification, "doctor": doctor, "backup": backup, "update": update}
    if args:
        if len(args) == 1 and args[0] in choices:
            choices[args[0]]()
        elif len(args) == 2 and args[0] == "restore":
            restore(args[1])
        else:
            raise SystemExit("用法：stock [" + "|".join(choices) + "|restore 文件|--version]")
        return 0
    while ENTRY.exists():
        print(f"\nVPS 库存监控 v{lib.VERSION}")
        for i, (label, _) in enumerate(MENU, 1):
            print(f"{i:2}. {label}")
        print(" 0. 退出")
        selected = input("请选择：").strip()
        if selected == "0":
            break
        if selected.isdigit() and 1 <= int(selected) <= len(MENU):
            try:
                MENU[int(selected)-1][1]()
            except ADMIN_ERRORS as exc:
                print("操作未完成：", exc)
            except KeyboardInterrupt:
                print("\n操作已中断。")
        else:
            print("请输入菜单编号。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (EOFError, KeyboardInterrupt):
        print()
    except ADMIN_ERRORS as exc:
        sys.exit("操作未完成：" + str(exc))
__VPS_STOCK_FILE_2__

cat >"$stage/setup_stock.py" <<'__VPS_STOCK_FILE_3__'
"""Install a validated release, replacing the service entry atomically."""
import fcntl
import grp
import hashlib
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import stockctl as ctl
import stocklib as lib

USER = "vpsstock"
STAGE = Path(__file__).resolve().parent


def run(*args):
    subprocess.run(args, check=True)


def public_parent(path):
    if path.exists():
        return
    public_parent(path.parent)
    path.mkdir(exist_ok=True)
    path.chmod(0o755)


def directory(path, mode, uid=0, gid=0):
    if path.is_symlink():
        raise ValueError(f"目标目录是符号链接：{path}")
    public_parent(path.parent)
    path.mkdir(exist_ok=True)
    os.chown(path, uid, gid)
    path.chmod(mode)


def account():
    try:
        user = pwd.getpwnam(USER)
    except KeyError:
        alpine = Path("/etc/alpine-release").exists()
        try:
            grp.getgrnam(USER)
        except KeyError:
            run(*(["addgroup", "-S", USER] if alpine else ["groupadd", "--system", USER]))
        shell = shutil.which("nologin") or "/sbin/nologin"
        if alpine:
            run("adduser", "-S", "-D", "-H", "-h", str(lib.DATA), "-s", shell, "-G", USER, USER)
        else:
            run("useradd", "--system", "--gid", USER, "--no-create-home", "--home-dir", str(lib.DATA), "--shell", shell, USER)
        user = pwd.getpwnam(USER)
    if user.pw_uid == 0 or user.pw_dir != str(lib.DATA) or grp.getgrgid(user.pw_gid).gr_name != USER:
        raise ValueError("现有 vpsstock 账号不属于本服务")
    return user


def switch(link, target):
    with tempfile.TemporaryDirectory(dir=link.parent, prefix=".stock-link-") as staging:
        tmp = Path(staging) / "link"
        tmp.symlink_to(target)
        os.replace(tmp, link)


def replace_file(path, content, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fp:
        tmp = Path(fp.name)
        try:
            fp.write(content)
            os.fchmod(fp.fileno(), mode)
            fp.flush()
            os.fsync(fp.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def prepare_release(installer):
    releases = ctl.BASE / "releases"
    directory(releases, 0o755)
    digest = hashlib.sha256(installer.read_bytes()).hexdigest()[:16]
    name = f"{lib.VERSION}-{digest}"
    target = releases / name
    temp = Path(tempfile.mkdtemp(dir=releases, prefix=".new-"))
    try:
        for filename in ("stocklib.py", "stockd.py", "stockctl.py"):
            data = (STAGE / filename).read_bytes()
            compile(data, filename, "exec")
            (temp / filename).write_bytes(data)
            (temp / filename).chmod(0o755 if filename == "stockctl.py" else 0o644)
        shutil.copyfile(installer, temp / "install.sh")
        (temp / "install.sh").chmod(0o755)
        temp.chmod(0o755)
        if target.is_dir():
            for item in temp.iterdir():
                os.replace(item, target / item.name)
            target.chmod(0o755)
        else:
            temp.rename(target)
    finally:
        if temp.exists():
            shutil.rmtree(temp)
    return Path("releases") / name


def install(installer):
    system = ctl.systemd()
    if not system and not (Path("/sbin/openrc-run").exists() and shutil.which("rc-service")):
        raise ValueError("需要正在运行的 systemd 或 OpenRC")
    unit = ctl.UNIT if system else ctl.RC
    unit_src = STAGE / ("stock.service" if system else "stock.openrc")
    entry_target = str(ctl.BASE / "current/stockctl.py")
    current = ctl.BASE / "current"
    marker = ctl.BASE / ".managed"
    if os.path.lexists(ctl.ENTRY) and not (ctl.ENTRY.is_symlink() and os.readlink(ctl.ENTRY) == entry_target):
        raise ValueError(f"{ctl.ENTRY} 已被其他程序占用")
    if (ctl.BASE.exists() or unit.exists()) and not marker.is_file():
        raise ValueError("目标目录或系统服务已存在，缺少本项目标记")
    if os.path.lexists(current) and not current.is_symlink():
        raise ValueError("current 不是安装程序管理的链接")
    user = account()
    directory(ctl.BASE, 0o755)
    marker.touch(mode=0o644, exist_ok=True)
    directory(lib.ETC, 0o750, gid=user.pw_gid)
    directory(lib.DATA, 0o750, user.pw_uid, user.pw_gid)
    if not system:
        directory(ctl.LOGDIR, 0o750, user.pw_uid, user.pw_gid)
    for name in ("telegram.json", "filters.json"):
        path = lib.ETC / name
        if path.is_symlink():
            raise ValueError(f"配置文件是符号链接：{path}")
        if path.exists():
            os.chown(path, 0, user.pw_gid)
            path.chmod(0o640)
    ctl.config_init()
    target = prepare_release(installer)
    old = os.readlink(current) if current.is_symlink() else None
    old_unit = unit.read_bytes() if unit.exists() else None
    fresh = old is None or old_unit is None
    running = ctl.active() if old_unit else False
    mode = 0o644 if system else 0o755
    public_parent(ctl.ENTRY.parent)
    enable_attempted = False
    try:
        switch(current, target)
        switch(ctl.ENTRY, entry_target)
        replace_file(unit, unit_src.read_bytes(), mode)
        if system:
            run("systemctl", "daemon-reload")
        if fresh or running:
            ctl.service("restart" if running else "start")
            if not ctl.active():
                raise RuntimeError("服务未能启动")
        if fresh:
            enable_attempted = True
            if system:
                run("systemctl", "enable", ctl.NAME + ".service")
            else:
                run("rc-update", "add", ctl.NAME, "default")
    except BaseException:
        if fresh:
            ctl.service("stop", quiet=True, check=False)
            if enable_attempted:
                args = ["systemctl", "disable", ctl.NAME + ".service"] if system else ["rc-update", "del", ctl.NAME, "default"]
                subprocess.run(args, check=False)
        if old is None:
            current.unlink(missing_ok=True)
            ctl.ENTRY.unlink(missing_ok=True)
        else:
            switch(current, old)
        if old_unit is None:
            unit.unlink(missing_ok=True)
        else:
            replace_file(unit, old_unit, mode)
        if system:
            run("systemctl", "daemon-reload")
        if running:
            ctl.service("restart")
        raise
    keep = {target.name, Path(old).name if old else ""}
    for d in (ctl.BASE / "releases").iterdir():
        if d.name not in keep and d.is_dir() and not d.is_symlink() and (d / "stockd.py").is_file():
            shutil.rmtree(d)
    print(f"\nVPS Stock Monitor v{lib.VERSION} 安装完成。")
    print("输入 stock 打开中文菜单。首次使用选 2 绑定 Telegram，再选 8 发送测试消息。")
    if not fresh and not running:
        print("服务之前处于停止状态，可从菜单 9 启动。")


if __name__ == "__main__":
    try:
        with Path("/run/vps-stock-monitor-install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            install(Path(sys.argv[1]).resolve(strict=True))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit("安装未完成：" + str(exc))
__VPS_STOCK_FILE_3__

cat >"$stage/stock.service" <<'__VPS_STOCK_FILE_4__'
[Unit]
Description=VPS Stock Monitor (StockPing)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=vpsstock
Group=vpsstock
ExecStart=/usr/bin/python3 -B -u /opt/vps-stock-monitor/current/stockd.py
Restart=always
RestartSec=5
UMask=0027
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/vps-stock-monitor

[Install]
WantedBy=multi-user.target
__VPS_STOCK_FILE_4__

cat >"$stage/stock.openrc" <<'__VPS_STOCK_FILE_5__'
#!/sbin/openrc-run
description="VPS Stock Monitor (StockPing)"
supervisor="supervise-daemon"
command="/usr/bin/python3"
command_args="-B -u /opt/vps-stock-monitor/current/stockd.py"
command_user="vpsstock:vpsstock"
respawn_delay=5
respawn_max=0
export VSM_LOG_TO_FILE=1

depend() {
    after net
}
__VPS_STOCK_FILE_5__

/usr/bin/python3 -B "$stage/setup_stock.py" "$0"
