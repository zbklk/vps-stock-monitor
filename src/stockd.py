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
