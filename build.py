"""Generate and check the self-contained POSIX installer."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
PAYLOAD = ("stocklib.py", "stockd.py", "stockctl.py", "setup_stock.py", "stock.service", "stock.openrc")


def render():
    parts = [(SRC / "install-header.sh").read_text("utf-8").rstrip(), ""]
    for index, name in enumerate(PAYLOAD):
        source = (SRC / name).read_text("utf-8").rstrip("\n")
        delimiter = f"__VPS_STOCK_FILE_{index}__"
        if delimiter in source.splitlines():
            raise ValueError("Unexpected heredoc delimiter in " + name)
        parts.extend([f"cat >\"$stage/{name}\" <<'{delimiter}'", source, delimiter, ""])
    parts.append('/usr/bin/python3 -B "$stage/setup_stock.py" "$0"\n')
    return "\n".join(parts).encode("utf-8")


if __name__ == "__main__":
    output = ROOT / "install.sh"
    result = render()
    if sys.argv[1:] == ["--check"]:
        sys.exit(0 if output.exists() and output.read_bytes() == result else "Rebuild install.sh with python3 build.py")
    output.write_bytes(result)
    output.chmod(0o755)
