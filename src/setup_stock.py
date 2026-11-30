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
