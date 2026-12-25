#!/usr/bin/python3
"""Install or remove Ubuntu App Uninstaller for the current desktop user."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile


APP = "ubuntu-app-uninstaller"
ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"


def launcher(binary, icon):
    """Quote the Exec argument first, then escape desktop-entry string values."""
    command = str(binary)
    if re.search(r"""[\s"'\\><~|&;$*?#()\x60]""", command):
        command = '"' + re.sub(r'(["\\$\x60])', r'\\\1', command) + '"'
    values = {"BINARY": str(binary), "COMMAND": command.replace("%", "%%"), "ICON": str(icon)}
    template = (ASSETS / (APP + ".desktop.in")).read_text(encoding="utf-8")
    return re.sub(r"@(BINARY|COMMAND|ICON)@",
                  lambda m: values[m[1]].replace("\\", "\\\\"), template).encode("utf-8")


def existing(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError(f"文件归属或类型不符，已停止操作。{path}")
    return path.read_bytes()


def write_file(path, content, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        tmp = Path(temp.name)
        try:
            temp.write(content)
            temp.flush()
            tmp.chmod(mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="为当前用户安装 Ubuntu 软件卸载器，重复运行可更新。")
    parser.add_argument("--uninstall", action="store_true", help="移除程序、菜单项和图标，保留用户数据")
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("请以普通桌面用户运行，无需 sudo。")

    home = Path.home()
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    if not data.is_absolute():
        data = home / ".local/share"
    if not home.is_absolute() or any(not str(p).isprintable() for p in (home, data)):
        parser.error("主目录和应用数据目录需使用不含控制字符的绝对路径。")
    binary = home / ".local/bin" / APP
    icon = data / "icons/hicolor/scalable/apps" / (APP + ".svg")
    menu = data / "applications" / (APP + ".desktop")
    receipt = data / APP / "install.json"
    files = {
        binary: ((ROOT / "ubuntu_app_uninstaller.py").read_bytes(), 0o755),
        icon: ((ASSETS / icon.name).read_bytes(), 0o644),
        menu: (launcher(binary, icon), 0o644),
    }
    # Only fixed destinations may be changed. Never take paths from a receipt.
    saved = existing(receipt)
    hashes = {p.name: hashlib.sha256(content).hexdigest() for p, (content, _) in files.items()}
    old = json.loads(saved) if saved is not None else {}
    if saved is not None and (not isinstance(old, dict) or old.keys() != hashes.keys()):
        raise ValueError(f"已有安装记录格式不符，已停止操作。{receipt}")
    for path, (content, _) in files.items():
        current = existing(path)
        if current is not None and current != content and hashlib.sha256(current).hexdigest() != old.get(path.name):
            raise ValueError(f"发现同名或已修改的文件，已停止操作。{path}")

    if args.uninstall:
        for path in (menu, icon, binary, receipt):
            path.unlink(missing_ok=True)
        print("已移除当前用户的程序、菜单项和图标。用户数据已保留。")
    else:
        for path, (content, mode) in files.items():
            write_file(path, content, mode)
        write_file(receipt, json.dumps(hashes, indent=2).encode("utf-8"), 0o600)
        print(f"已安装到 {binary}。请从应用菜单启动「Ubuntu 软件卸载器」。")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        raise SystemExit(f"操作未完成。{error}")
