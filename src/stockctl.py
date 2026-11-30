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
