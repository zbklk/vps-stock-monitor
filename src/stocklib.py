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
