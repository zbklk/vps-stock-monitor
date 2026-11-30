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
