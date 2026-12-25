#!/usr/bin/python3
"""Ubuntu 软件卸载器 · GTK 3 / Python 3.8+."""

import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import stat
import tempfile
import threading
import time
import zlib
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango


TITLE = "Ubuntu 软件卸载器"
PAGE_SIZE = 50
DPKG = "/usr/bin/dpkg-query"
APT = "/usr/bin/apt-get"
SNAP = "/usr/bin/snap"
POLKIT = "/usr/bin/pkexec"
DEB_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]+(?::[a-z0-9-]+)?")
SNAP_NAME = re.compile(r"[a-z0-9][a-z0-9-]*(?:_[a-z0-9]+)?")
QUERY = ("\t".join("${" + key + "}" for key in (
    "binary:Package", "db:Status-Status", "Architecture", "Version",
    "Installed-Size", "Essential", "Protected", "Priority", "db:Status-Want",
    "db:Status-Eflag", "binary:Summary")) + "\n")
STATES = {"installed": "已安装", "unpacked": "已解包，尚未配置",
          "half-configured": "配置未完成", "half-installed": "安装未完成",
          "triggers-awaited": "等待触发器", "triggers-pending": "触发器待处理",
          "reinstreq": "需要重新安装", "launcher": "桌面入口", "command": "本地命令"}
SOURCES = {"deb": "DEB", "snap": "Snap", "local": "本地"}
ORIGINS = {"user": "用户安装", "preinstalled": "系统预装", "auto": "自动依赖", "unknown": "来源待确认"}
GROUPS = [
    ("apps", "桌面应用", "view-app-grid-symbolic"),
    ("user", "用户安装", "avatar-default-symbolic"),
    ("preinstalled", "系统预装", "emblem-system-symbolic"),
    ("unknown", "来源待确认", "dialog-question-symbolic"),
    ("issues", "安装异常", "dialog-warning-symbolic"),
    ("all", "全部软件", "view-grid-symbolic"),
    ("deb", "DEB 软件包", "package-x-generic-symbolic"),
    ("snap", "Snap 应用", "system-software-install-symbolic"),
    ("local", "本地入口", "folder-symbolic"),
]
SORTS = ("应用优先", "占用从大到小", "名称 A–Z", "最近安装")
MARKS = (("", "全部标记"), ("manual", "手动安装"), ("auto", "自动安装"))
BRAND = b"""<svg width="64" height="64" viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg">
<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
<stop stop-color="#8069ff"/><stop offset="1" stop-color="#4436bb"/></linearGradient></defs>
<rect x="1" y="1" width="62" height="62" rx="17" fill="url(#bg)"/>
<path d="M14 21 32 11 50 21 32 31Z" fill="white"/>
<path d="m13 25 17 9v19l-17-9Z" fill="#e4dfff"/>
<path d="m51 25-17 9v19l17-9Z" fill="#bcb3ff"/>
<path d="m22 16 19 10-4 2-19-10Z" fill="#ad9fff"/>
<circle cx="48" cy="47" r="11" fill="#ff7245"/>
<path d="M43 47h10" stroke="#fff" stroke-width="3.6" stroke-linecap="round"/>
</svg>"""


def human_size(n):
    if n is None:
        return "—"
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            digits = 1 if value < 100 and unit != "B" else 0
            return f"{value:.{digits}f} {unit}"
        value /= 1024


def read_command(args, timeout=30, accepted=(0,)):
    result = subprocess.run(args, capture_output=True, encoding="utf-8",
                            errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
    if result.returncode not in accepted:
        raise RuntimeError(result.stderr.strip() or f"{args[0]} 读取失败")
    return result.stdout


@dataclass
class Item:
    source: str
    name: str
    version: str = ""
    size: Optional[int] = None
    state: str = "installed"
    arch: str = ""
    manual: Optional[bool] = None
    description: str = ""
    locked: str = ""
    title: str = ""
    icon: str = ""
    location: str = ""
    apps: list = field(default_factory=list)
    aliases: set = field(default_factory=set)
    terms: str = ""
    groups: set = field(default_factory=set)
    executable: str = ""
    desktop_ids: set = field(default_factory=set)
    origin: str = "unknown"
    evidence: str = ""
    installed_on: str = ""

    @property
    def key(self):
        return self.source, self.location if self.source == "local" else self.name

    @property
    def issue(self):
        return self.source == "deb" and self.state != "installed"

    @property
    def status(self):
        return STATES.get(self.state, self.state)

    @property
    def protected_app(self):
        identifiers = (self.name, self.title, os.path.basename(self.executable), *self.desktop_ids, *self.apps)
        return any(re.search(r"chat[ -]?gpt|codex", identifier, re.I) for identifier in identifiers)

    @property
    def restriction(self):
        if self.protected_app:
            return "已保护 Codex 和 ChatGPT 相关软件，仅供查看。"
        if self.issue:
            return f"dpkg 状态为 {self.state}。安装尚未完成，仅显示软件包信息。"
        if self.source == "local":
            return "本地程序或入口仅供查看。请通过原安装方式管理此项。"
        return self.locked

    @property
    def batch_restriction(self):
        if self.restriction:
            return self.restriction
        if self.origin == "preinstalled" or self.manual is False:
            return "系统预装和自动安装的包不能批量勾选，请单独核对卸载影响。"
        if self.apps or (self.manual and self.origin == "user"):
            return ""
        return "仅桌面应用或能识别为用户安装的手动包可批量卸载。"

    def index(self):
        self.title = self.title or self.name
        self.groups = {"all", self.source}
        if self.origin != "auto":
            self.groups.add(self.origin)
        if self.apps:
            self.groups.add("apps")
        if self.manual is not None:
            self.groups.add("manual" if self.manual else "auto")
        if self.issue:
            self.groups.add("issues")
        self.terms = " ".join((self.title, self.name, self.version, self.arch, self.description,
                               self.state, self.status, SOURCES[self.source], self.location,
                               ORIGINS[self.origin], self.installed_on, *self.apps,
                               *self.desktop_ids, *self.aliases)).casefold()


@lru_cache(maxsize=1)
def native_arch():
    try:
        return read_command(["/usr/bin/dpkg", "--print-architecture"]).strip()
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return ""


def read_debs(notes):
    listing = read_command([DPKG, "-W", "-f=" + QUERY], timeout=60)
    try:
        manual = set(read_command(["/usr/bin/apt-mark", "showmanual"]).splitlines())
        arch = native_arch()
    except (OSError, subprocess.SubprocessError, RuntimeError):
        notes.append("无法读取 APT 手动安装标记，已保留软件包列表。")
        manual, arch = None, ""
    packages = {}
    for line in listing.splitlines():
        fields = line.split("\t", 10)
        if len(fields) != 11:
            continue
        name, state, cpu, version, kib, essential, protected, priority, want, err, summary = fields
        if state in ("not-installed", "config-files") or not DEB_NAME.fullmatch(name):
            continue
        base = name.partition(":")[0]
        marked = None if manual is None else (
            name in manual or base + ":" + cpu in manual or (cpu in (arch, "all") and base in manual))
        reason = ""
        if essential == "yes" or protected == "yes" or priority == "required":
            reason = "系统必需或受保护的软件包，已禁用卸载。"
        elif want == "hold":
            reason = "软件包已被锁定，已禁用卸载。"
        elif want in ("deinstall", "purge"):
            reason = "软件包已登记待移除，请先核对包管理状态。"
        if err == "reinstreq":
            state = err
        packages[name] = Item("deb", name, version, int(kib)*1024 if kib.isdigit() else None,
                              state, cpu, marked, summary.strip(), reason)
    return packages


def desktop_owners(packages):
    owners = {}
    keys = {p.name.partition(":")[0] + ":" + p.arch: p.name for p in packages.values()}
    keys.update({name: name for name in packages})
    for p in packages.values():
        if p.arch in (native_arch(), "all") and ":" in p.name:
            keys.setdefault(p.name.partition(":")[0], p.name)
    listing = read_command([DPKG, "-S", "/usr/share/applications/*.desktop"], accepted=(0, 1))
    for line in listing.splitlines():
        owner, sep, path = line.partition(": ")
        if sep and owner in keys and path.startswith("/usr/share/applications/"):
            owners[path] = packages[keys[owner]]
    return owners


def desktop_entry(path):
    """Read launcher metadata only. No command from a desktop file is executed."""
    key = GLib.KeyFile()
    key.load_from_file(str(path), GLib.KeyFileFlags.KEEP_TRANSLATIONS)

    def get(name, locale=False):
        try:
            if locale:
                return key.get_locale_string("Desktop Entry", name, "zh_CN").strip()
            return key.get_string("Desktop Entry", name).strip()
        except (GLib.Error, AttributeError):
            return ""

    if get("Type") != "Application" or any(get(k).lower() == "true" for k in ("NoDisplay", "Hidden")):
        return
    title = get("Name", True) or get("Name")
    if not title:
        return
    aliases = {path.stem, get("Name"), get("GenericName"), get("GenericName", True),
               get("StartupWMClass"), get("Keywords", True), get("Keywords")}
    aliases.update(s.split("/", 1)[1] for s in get("MimeType").split(";")
                   if s.startswith("x-scheme-handler/") and s not in (
                       "x-scheme-handler/http", "x-scheme-handler/https", "x-scheme-handler/file"))
    try:
        words = shlex.split(get("Exec"))
    except ValueError:
        words = []
    executable = ""
    for word in words:
        if not word.startswith(("-", "%")) and "=" not in word and os.path.basename(word) != "env":
            executable = word
            aliases.add(os.path.basename(word))
            break
    return (title, get("Icon"), get("Comment", True) or get("Comment"), aliases,
            get("X-SnapInstanceName"), executable)


def snap_item(name):
    current = Path("/snap") / name / "current"
    version, size = "", None
    try:
        revision = current.resolve(strict=True).name
        with (current / "meta/snap.yaml").open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if line.startswith("version:"):
                    version = line.partition(":")[2].strip().strip("'\"")
                    break
        size = (Path("/var/lib/snapd/snaps") / f"{name}_{revision}.snap").stat().st_size
    except (OSError, RuntimeError):
        pass
    return Item("snap", name, version, size, location=str(current),
                locked="" if current.is_dir() and os.path.isfile(SNAP) else "未找到可用的 Snap 安装记录。")


def catalog():
    notes = []
    try:
        debs = read_debs(notes)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        debs = {}
        notes.append("无法读取 dpkg 软件包\n" + str(exc))
    try:
        owners = desktop_owners(debs) if debs else {}
    except (RuntimeError, OSError, subprocess.SubprocessError):
        owners = {}
        notes.append("无法核对部分桌面入口的归属，未匹配的入口仅供查看。")
    entries = {p.key: p for p in debs.values()}
    local_bin = Path.home() / ".local/bin"
    linked = set()
    directories = [Path("/usr/share/applications"), Path("/usr/local/share/applications"),
                   Path(GLib.get_user_data_dir()) / "applications",
                   Path("/var/lib/snapd/desktop/applications")]
    for folder in directories:
        for path in sorted(folder.glob("*.desktop")):
            if path.name == "ubuntu-app-uninstaller.desktop" or not path.is_file():
                continue
            try:
                data = desktop_entry(path)
            except (OSError, GLib.Error, UnicodeError, ValueError):
                continue
            if not data:
                continue
            title, icon, description, aliases, snap, exe = data
            item = owners.get(str(path))
            if folder == directories[-1] and SNAP_NAME.fullmatch(snap):
                item = entries.get(("snap", snap)) or snap_item(snap)
            if item is None:
                item = Item("local", path.stem, state="launcher", location=str(path))
                item.executable = exe
                if exe.startswith("/"):
                    linked.add(exe)
                    item.aliases.add(exe)
            if title not in item.apps:
                item.apps.append(title)
            item.desktop_ids.add(path.stem)
            if not item.title or (title.casefold().replace(" ", "-") == item.name.casefold()):
                item.title, item.icon = title, icon
                if item.description:
                    item.aliases.add(item.description)
                item.description = description or item.description
            item.aliases.update(aliases)
            entries[item.key] = item
    for path in sorted(local_bin.glob("*")):
        if (path.name == "ubuntu-app-uninstaller" or str(path) in linked or
                not path.is_file() or not os.access(path, os.X_OK)):
            continue
        item = Item("local", path.name, state="command", location=str(path),
                    icon="utilities-terminal", description="当前用户目录中的可执行命令")
        if path.is_symlink():
            item.executable = os.path.realpath(str(path))
            item.aliases.add(item.executable)
        entries[item.key] = item
    items = list(entries.values())
    try:
        enrich_catalog(items, notes)
    except (OSError, ValueError, RuntimeError) as exc:
        notes.append("部分来源信息不可用。" + str(exc))
    for item in items:
        item.index()
    return items, notes


def _install_records(notes):
    """Read package events, not log mtimes or upgrade dates. Never retain command lines."""
    def records(path):
        opened = gzip.open if path.suffix == ".gz" else open
        try:
            with opened(path, "rt", encoding="utf-8", errors="replace") as stream:
                return stream.read()
        except FileNotFoundError:
            return ""
        except (OSError, EOFError, zlib.error):
            notes.append(f"无法读取 {path.name}，部分安装来源或日期可能未知。")
            return ""

    def rotated(folder, name):
        files = []
        for path in Path(folder).glob(name + "*"):
            match = re.fullmatch(re.escape(name) + r"(?:\.(\d+))?(?:\.gz)?", path.name)
            if match:
                files.append((int(match[1] or 0), path))
        for _, path in sorted(files, reverse=True):
            yield records(path)

    def fields(block):
        return dict(re.findall(r"^([A-Za-z-]+):[ \t]*(.*)$", block, re.M))

    initial = set()
    for block in records(Path("/var/log/installer/initial-status.gz")).split("\n\n"):
        row = fields(block)
        if row.get("Status", "").endswith(" installed") and "Package" in row and "Architecture" in row:
            initial.add((row["Package"], row["Architecture"]))
    seed_text = records(Path("/var/lib/snapd/seed/seed.yaml"))
    seeds = set(re.findall(r'''^[ \t]*(?:-[ \t]+)?name:[ \t]*["']?([a-z0-9-]+)\b''', seed_text, re.M))
    apt, dpkg = {}, {}
    for text in rotated("/var/log/apt", "history.log"):
        for block in text.split("\n\n"):
            row = fields(block)
            day = row.get("Start-Date", "")[:10]
            if not re.fullmatch(r"\d{4}-\d\d-\d\d", day) or "End-Date" not in row or "Error" in row:
                continue
            requested = bool(re.search(r"\([1-9]\d*\)$", row.get("Requested-By", "")))
            local_deb = bool(re.search(r'''\.deb(?:["'\s]|$)''', row.get("Commandline", ""), re.I))
            for action in ("Remove", "Purge", "Install"):
                for pkg, meta in re.findall(r"([a-z0-9][a-z0-9+.-]+(?::[a-z0-9-]+)?) \(([^)]*)\)",
                                            row.get(action, "")):
                    base, _, cpu = pkg.partition(":")
                    key = base, cpu or native_arch()
                    if action == "Install":
                        apt[key] = day, requested, local_deb, "automatic" in meta
                    else:
                        apt.pop(key, None)
    for text in rotated("/var/log", "dpkg.log"):
        for day, action, pkg in re.findall(
                r"^(\d{4}-\d\d-\d\d) \d\d:\d\d:\d\d (install|remove|purge) (\S+) ", text, re.M):
            base, _, cpu = pkg.partition(":")
            dpkg[base, cpu or native_arch()] = day if action == "install" else ""
    return initial, seeds, apt, dpkg


def _portable_apps(items):
    """Only recognize executable AppImages with a local ELF AppImage signature."""
    home = Path.home()
    paths = {os.path.realpath(p.executable) for p in items if p.executable.startswith("/")}
    for folder in (home / "Applications", home / "Downloads", home / "Desktop", home / "下载", home / "桌面"):
        if folder.is_symlink() or not folder.is_dir():
            continue
        for path in folder.glob("*"):
            if path.suffix.casefold() != ".appimage" or path.is_symlink() or not path.is_file():
                continue
            if str(path) in paths or not os.access(path, os.X_OK):
                continue
            try:
                with path.open("rb") as file:
                    header = file.read(11)
                if header[:4] != b"\x7fELF" or header[8:] not in (b"AI\x01", b"AI\x02"):
                    continue
                items.append(Item("local", path.name, title=path.stem, state="AppImage",
                                  description="可独立运行的 AppImage 文件", location=str(path),
                                  apps=[path.stem], size=path.stat().st_size))
            except OSError:
                continue


def enrich_catalog(items, notes):
    """Classify by evidence. The APT manual flag alone does not prove who installed a package."""
    initial, seeds, apt, dpkg = _install_records(notes)
    _portable_apps(items)
    home = Path.home()
    for item in items:
        item.origin, item.evidence, item.installed_on = "unknown", "没有足够的安装记录。", ""
        if item.source == "deb":
            base = item.name.partition(":")[0]
            key = base, item.arch
            event = apt.get(key)
            if item.arch == "all" and not event:
                event = apt.get((base, native_arch()))
            day = dpkg.get(key, event[0] if event else "")
            if event and day != event[0]:
                event = None
            if not item.issue:
                item.installed_on = day
            if key in initial:
                item.origin, item.evidence = "preinstalled", "系统安装时的 dpkg 清单中已有此软件包。"
            elif item.manual is False:
                item.origin, item.evidence = "auto", "APT 当前将此包标记为自动安装。"
            elif event and not event[3] and (event[1] or event[2]):
                item.origin = "user"
                item.evidence = ("APT 记录了本地 DEB 安装，本包未标为随附依赖。" if event[2] else
                                 "APT 记录了用户发起的安装，本包未标为随附依赖。")
            elif item.apps and item.manual and not item.locked and (initial or day):
                item.origin = "user"
                basis = "原始清单未包含此包" if initial else "dpkg 有新增安装记录"
                item.evidence = f"{basis}，且有桌面入口和手动标记，据此推断。"
            elif item.manual:
                item.evidence = "仅有手动安装标记，无法确认安装来源。"
        elif item.source == "snap" and seeds:
            if item.name in seeds:
                item.origin, item.evidence = "preinstalled", "已列在系统初始 Snap 清单中。"
            elif item.apps and not item.locked:
                item.origin, item.evidence = "user", "不在初始 Snap 清单中，依据桌面入口推断为后加应用。"
        elif item.source == "local":
            if item.state == "AppImage":
                item.origin, item.evidence = "user", "用户目录中的独立 AppImage，可执行不代表已运行。"
            elif item.state == "command" and home in Path(item.location).parents:
                item.evidence = "用户目录内的命令入口，可能由其他软件创建，未确认是独立安装。"
            elif home in Path(item.executable).parents and Path(item.executable).is_file():
                item.origin, item.evidence = "user", "桌面入口指向用户目录中的程序，据此推断。"
            else:
                item.evidence = "仅发现桌面入口，无法确认对应软件的安装来源。"


def removal_path():
    return Path(GLib.get_user_data_dir()) / "ubuntu-app-uninstaller" / "removed.json"


def previous_removals():
    """Keep names for later scans, never treat the user's record as proof of ownership."""
    path = removal_path()
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
            return []
        records = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    result = []
    if not isinstance(records, list):
        return result
    for data in records[-600:]:
        if not isinstance(data, dict):
            continue
        source, name = data.get("source"), data.get("name")
        pattern = DEB_NAME if source == "deb" else SNAP_NAME
        if source not in ("deb", "snap") or not isinstance(name, str) or not pattern.fullmatch(name):
            continue
        ids = data.get("desktop_ids")
        if not isinstance(ids, list):
            continue
        ids = {s for s in ids[:24] if isinstance(s, str) and re.fullmatch(r"[\w@.+-]{1,100}", s)}
        title = data.get("title")
        title = title[:100] if isinstance(title, str) and title.isprintable() else name
        result.append(Item(source, name, title=title, desktop_ids=ids))
    return result


def remember_removals(items):
    if not items:
        return ""
    path = removal_path()
    temporary = None
    try:
        previous = previous_removals()
        order = {item.key: item for item in previous}
        for item in items:
            order.pop(item.key, None)
            order[item.key] = item
        rows = [dict(source=p.source, name=p.name, title=p.title[:100],
                     desktop_ids=sorted(p.desktop_ids)[:24]) for p in list(order.values())[-600:]]
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.is_symlink() or path.parent.stat().st_uid != os.getuid():
            return "本地记录目录不可用。"
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=".removed-", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(rows, stream, ensure_ascii=False)
        os.replace(temporary, path)
        return ""
    except OSError as error:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
        return "未能保存本次卸载的名称，稍后全局扫描可能不完整。" + str(error)




@dataclass
class Residue:
    path: Path
    title: str
    kind: str
    size: Optional[int]
    reason: str
    evidence: str
    identity: tuple = ()


# Only a known package/directory pair may become actionable. Neither desktop
# metadata nor the history file can add new rules or arbitrary target paths.
_OWNED_DIRS = {
    "vlc": "vlc", "mpv": "mpv", "smplayer": "smplayer", "geany": "geany",
    "typora": "Typora", "cherrystudio": "CherryStudio", "apifox": "Apifox",
    "drawio": "draw.io", "notepadqq": "Notepadqq", "code": "Code",
    "code-insiders": "Code - Insiders", "cursor": "Cursor", "qoder": "Qoder",
    "trae-cn": "Trae CN", "raylink": "RayLink", "sunloginclient": "SunloginClient",
    "gimp": "GIMP", "inkscape": "inkscape", "audacity": "audacity",
    "blender": "blender", "krita": "krita", "obs-studio": "obs-studio",
    "kdenlive": "kdenlive", "transmission-gtk": "transmission",
    "google-chrome-stable": "google-chrome", "chromium": "chromium",
    "microsoft-edge-stable": "microsoft-edge", "workbuddy": "WorkBuddy",
    "baidunetdisk": "baidunetdisk",
}
_PROFILE_CACHES = {"code", "code-insiders", "cursor", "qoder", "trae-cn", "cherrystudio",
                   "typora", "apifox", "drawio", "workbuddy"}
_CACHE_CHILDREN = ("Cache", "Code Cache", "GPUCache", "DawnCache", "CachedData",
                   "CachedExtensionVSIXs", "CachedProfilesData")
_EXTRA_READ_ONLY = {
    "chat2db-local": ("Chat2DB", "Chat2DB Local"), "chat2db-pro": ("Chat2DB", "Chat2DB Pro"),
    "wps-office": ("Kingsoft", "kingsoft"), "bytedance-feishu-stable": ("Lark", "Feishu"),
    "wemeetapp": ("wemeet", "TencentMeeting"), "wechat": ("WeChat", "wechat"),
    "cherrystudio": ("Cherry Studio",), "google-chrome-stable": ("google-chrome",),
    "org.gnome.gedit": ("gedit",), "virt-manager": ("virt-manager",),
}
_SAFE_CONFIG = {"vlc", "mpv", "smplayer", "geany", "notepadqq", "inkscape", "kdenlive"}
_SKIP_DIRS = {"applications", "bin", "data", "cache", "config", "desktop", "fonts",
              "icons", "mime", "keyrings", "trash", "systemd", "autostart", "dconf",
              "gnupg", "ssh", "pki", "system", "local", "share", "snap", "flatpak",
              "passwords", "credentials", "openai", "codex", "chatgpt", "ubuntu-app-uninstaller"}


def _residue_ids(item):
    if item.protected_app:
        return set()
    name = item.name.partition(":")[0]
    ids = {name, *getattr(item, "desktop_ids", set()), *_EXTRA_READ_ONLY.get(name, ())}
    if name in _OWNED_DIRS:
        ids.add(_OWNED_DIRS[name])
    return {s for s in ids if isinstance(s, str) and
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ +@-]{1,100}", s)
            and s.casefold() not in _SKIP_DIRS and not re.search(r"codex|chatgpt", s, re.I)}


def _removed_debs(cancel, notes):
    removed, configs, active = {}, {}, set()
    data = read_command([DPKG, "-W", "-f=${binary:Package}\\t${db:Status-Status}\\t${Conffiles}\\n@@\\n"])
    for record in data.split("\n@@\n"):
        fields = record.split("\t", 2)
        if len(fields) != 3 or not DEB_NAME.fullmatch(fields[0]):
            continue
        name, state, files = fields
        name = name.partition(":")[0]
        if state == "config-files":
            removed[name] = "dpkg 配置记录"
            for path in re.findall(r"^ (/etc/[^\n]+?) [0-9a-f]{32}(?: obsolete)?$", files, re.M):
                if ".." not in Path(path).parts:
                    configs[Path(path)] = name
        elif state != "not-installed":
            active.add(name)
    logs = []
    for log in Path("/var/log").glob("dpkg.log*"):
        match = re.fullmatch(r"dpkg\.log(?:\.(\d+))?(?:\.gz)?", log.name)
        if match:
            logs.append((int(match[1] or 0), log))
    pending, finished = set(), set()
    for _, log in sorted(logs, reverse=True):
        try:
            with (gzip.open if log.suffix == ".gz" else open)(log, "rt", errors="replace") as lines:
                for line in lines:
                    if cancel.is_set():
                        return {}, {}, active
                    fields = line.split()
                    if len(fields) < 5:
                        continue
                    action = fields[2]
                    package = fields[4] if action == "status" else fields[3]
                    if not DEB_NAME.fullmatch(package):
                        continue
                    if action in ("remove", "purge"):
                        pending.add(package)
                    elif action in ("install", "upgrade") or (action == "status" and fields[3] == "installed"):
                        pending.discard(package)
                        finished.discard(package)
                    elif (action == "status" and package in pending
                          and fields[3] in ("not-installed", "config-files")):
                        pending.discard(package)
                        finished.add(package)
        except (OSError, EOFError, zlib.error):
            pending.clear()
            notes.append("部分 dpkg 历史无法读取，扫描范围可能不完整。")
    for package in finished:
        removed.setdefault(package.partition(":")[0], "dpkg 移除历史")
    return removed, configs, active


def _mount_paths():
    # Also catches bind mounts, which may have the same st_dev as their parent.
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as stream:
        return {Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
                for line in stream}


def _private_parent(path):
    home = Path.home()
    if home not in path.parents or ".." in path.parts or home.resolve() != home:
        return False
    node = home
    for part in ("", *path.relative_to(home).parts[:-1]):
        node = node / part
        info = node.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & stat.S_IWOTH):
            return False
    return True


def _measure_residue(path, mounts, cancel, budget, ignore=()):
    """Read metadata only, via directory FDs. Never traverse links or mounts."""
    uid = os.getuid()
    root_stat = path.lstat()
    digest = hashlib.sha256()
    limit = time.monotonic() + 3
    size = 0
    partial = False

    def visit(folder, parent_fd, depth):
        nonlocal size, partial
        if depth > 55 or folder in mounts:
            raise ValueError("目录过深或包含挂载点")
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        fd = os.open(folder if parent_fd is None else folder.name, flags, dir_fd=parent_fd)
        try:
            info = os.fstat(fd)
            if info.st_uid != uid or info.st_dev != root_stat.st_dev:
                raise ValueError("包含其他用户的目录或挂载点")
            with os.scandir(fd) as entries:
                for entry in entries:
                    if not depth and entry.name in ignore:
                        continue
                    budget[0] -= 1
                    if cancel.is_set() or budget[0] < 0 or time.monotonic() > limit:
                        raise ValueError("已取消或超出统计上限")
                    st = entry.stat(follow_symlinks=False)
                    child = folder / entry.name
                    if child in mounts or st.st_dev != root_stat.st_dev or st.st_uid != uid:
                        partial = True
                        continue
                    digest.update(os.fsencode(child) + b"\0")
                    digest.update(repr((st.st_ino, st.st_ctime_ns, st.st_size)).encode())
                    if stat.S_ISDIR(st.st_mode):
                        visit(child, fd, depth + 1)
                    elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
                        size += st.st_size
                    else:
                        partial = True
        finally:
            os.close(fd)

    visit(path, None, 0)
    stamp = (root_stat.st_dev, root_stat.st_ino, root_stat.st_ctime_ns)
    check = path.lstat()
    if stamp != (check.st_dev, check.st_ino, check.st_ctime_ns):
        raise ValueError("扫描时目录已发生变化")
    if partial:
        return size, ()
    return size, (*stamp, digest.digest())


def scan_residues(targets, current, cancel):
    """Return associated files, defaulting to view-only for ambiguous ownership."""
    notes, rows, matches = [], [], {}
    removed, configs, active = _removed_debs(cancel, notes)
    if cancel.is_set():
        return [], []
    active_ids = {s.casefold() for item in current for s in _residue_ids(item)}
    active_ids.update(name.casefold() for name in active)
    for item in current:
        if item.executable:
            active_ids.add(Path(item.executable).name.casefold())
        active_ids.add(item.title.casefold())
        active_ids.update(a.casefold() for a in item.aliases if isinstance(a, str) and a)
    for base in (Path("/snap"), Path("/var/lib/flatpak/app"),
                 Path(GLib.get_user_data_dir()) / "flatpak/app"):
        if base.is_dir():
            for pkg in base.glob("*"):
                active_ids.add(pkg.name.casefold())
                active_ids.add(pkg.name.rsplit(".", 1)[-1].casefold())
    if targets is None:
        sources = {("deb", name): Item("deb", name) for name in removed if name not in active}
        installed_keys = {(p.source, p.name.partition(":")[0]) for p in current}
        for item in previous_removals():
            key = (item.source, item.name.partition(":")[0])
            if key not in installed_keys and key[1] not in active and not item.protected_app:
                sources[key] = item
    else:
        sources = {(i.source, i.name.partition(":")[0]): i for i in targets}

    for path, name in configs.items():
        if ("deb", name) not in sources:
            continue
        try:
            if path.resolve() == path and stat.S_ISREG(path.lstat().st_mode):
                rows.append(Residue(path, name, "系统配置", path.lstat().st_size,
                                    "由 dpkg 管理，仅供查看", "dpkg 登记的系统配置文件"))
        except (OSError, RuntimeError):
            continue

    home = Path.home()
    roots = [(Path(GLib.get_user_cache_dir()), "应用缓存", home / ".cache"),
             (Path(GLib.get_user_config_dir()), "用户配置", home / ".config"),
             (Path(os.getenv("XDG_STATE_HOME") or home / ".local/state"), "应用状态", home / ".local/state"),
             (Path(GLib.get_user_data_dir()), "用户数据", home / ".local/share")]
    children = {}
    for key, item in sources.items():
        if cancel.is_set():
            return [], []
        for token in _residue_ids(item):
            for folder, kind, default in roots:
                if folder.is_absolute() and home in folder.parents and ".." not in folder.parts:
                    matches.setdefault(folder / token, {})[key] = (kind, folder == default)
            if item.source == "snap" and token == item.name and SNAP_NAME.fullmatch(token):
                matches.setdefault(home / "snap" / token, {})[key] = ("Snap 数据", False)
            if token == key[1] or token in item.desktop_ids:
                launcher = Path(GLib.get_user_data_dir()) / "applications" / (token + ".desktop")
                matches.setdefault(launcher, {})[key] = ("桌面入口", False)
        if key[0] == "deb" and key[1] in _PROFILE_CACHES:
            config = Path(GLib.get_user_config_dir())
            parent = config / _OWNED_DIRS[key[1]]
            if config == home / ".config":
                children[parent] = _CACHE_CHILDREN
                for sub in _CACHE_CHILDREN:
                    matches.setdefault(parent / sub, {})[key] = ("应用缓存", True)
    try:
        mounts = _mount_paths()
    except (OSError, IndexError):
        notes.append("无法读取系统挂载信息，未扫描用户目录。")
        return rows, notes
    budget = [100000]
    for path, owners in sorted(matches.items(), key=lambda pair: pair[0].parent not in children):
        if cancel.is_set():
            return [], []
        try:
            if not _private_parent(path):
                continue
            top = path.lstat()
        except (OSError, RuntimeError):
            continue
        key = next(iter(owners))
        kind, default = owners[key]
        source, name = key
        item = sources[key]
        if kind == "桌面入口":
            if stat.S_ISREG(top.st_mode):
                rows.append(Residue(path, item.title or name, kind, top.st_size,
                                    "可能指向其他安装，仅供查看", "桌面入口 ID 匹配"))
            continue
        ids = {s.casefold() for s in _residue_ids(item)}
        known_child = (name in _PROFILE_CACHES and path.parent in children and
                       path.parent.name == _OWNED_DIRS[name] and path.name in _CACHE_CHILDREN)
        allowed = source == "deb" and (_OWNED_DIRS.get(name) == path.name or known_child)
        evidence = removed.get(name, "关联软件") + (" · 专属目录规则" if allowed else " · 标识符同名")
        if path in children:
            evidence += " · 大小不含单列的缓存目录"
        reason = ""
        if len(owners) > 1 or (known_child and len(matches.get(path.parent, {})) > 1):
            reason = "多个条目可能共用该目录"
        elif name in active or ids.intersection(active_ids) or (allowed and shutil.which(name)):
            reason = "仍有对应安装或本地入口"
        elif item.restriction or source != "deb" or not default:
            reason = "受保护或非标准目录"
        elif not allowed or name not in removed:
            reason = "缺少明确的归属或卸载记录"
        elif kind != "应用缓存" and not (kind == "用户配置" and name in _SAFE_CONFIG):
            reason = "可能包含个人数据，仅供查看"
        size, identity = None, ()
        if stat.S_ISREG(top.st_mode):
            size = top.st_size
            reason = "单个文件仅供查看"
        elif (not stat.S_ISDIR(top.st_mode) or top.st_uid != os.getuid() or path in mounts
                or any(p in mounts and home in p.parents for p in path.parents)):
            reason = "链接、挂载点或非本人目录"
        else:
            try:
                size, identity = _measure_residue(path, mounts, cancel, budget, children.get(path, ()))
                if not identity:
                    reason = "仅统计普通文件，已跳过链接、挂载点或非本人文件。只供查看"
            except (OSError, ValueError) as error:
                reason = str(error) if isinstance(error, ValueError) else "无法完整读取目录"
        rows.append(Residue(path, item.title or name, kind, size, reason, evidence, identity))
    rows.sort(key=lambda r: (bool(r.reason), -(r.size or 0), str(r.path)))
    return rows, list(dict.fromkeys(notes))


def trash_residues(rows, targets, cancel):
    """Only move previously inspected, explicitly selected and unchanged directories."""
    current, warnings = catalog()
    if warnings or not current:
        return 0, ["软件清单不完整，未移动任何文件。", *warnings]
    fresh, notes = scan_residues(targets, current, cancel)
    by_path = {r.path: r for r in fresh if not r.reason and r.identity}
    count = 0
    for row in rows:
        if cancel.is_set():
            break
        path = row.path
        if row.reason or row != by_path.pop(path, None):
            notes.append(f"{path} 的内容或归属发生变化，已跳过。")
            continue
        try:
            if not _private_parent(path) or _measure_residue(path, _mount_paths(), cancel, [100000])[1] != row.identity:
                raise ValueError("目录已变化")
            if cancel.is_set():
                break
            if not Gio.File.new_for_path(str(path)).trash(None):
                raise ValueError("系统回收站不可用")
            count += 1
        except (GLib.Error, OSError, ValueError, RuntimeError, IndexError) as error:
            notes.append(f"{path} 未移入回收站。{error}")
    return count, notes


@dataclass
class Plan:
    items: list
    purge: bool
    affected: list = field(default_factory=list)  # Canonical DEB names, including dependencies.
    log: str = ""
    block: str = ""
    single: bool = False  # Explicit dpkg fallback, never an automatic retry.
    dependency_error: bool = False
    revisions: dict = field(default_factory=dict)


def _check_target(item, batch=False):
    valid = {"deb": DEB_NAME, "snap": SNAP_NAME}.get(item.source)
    if valid is None or not valid.fullmatch(item.name):
        raise ValueError("不支持的来源或名称无效。")
    if item.protected_app:
        raise ValueError(f"{item.name} 受保护，已停止操作。")
    reason = item.restriction or (item.batch_restriction if batch else "")
    if reason or item.state != "installed":
        raise ValueError(f"{item.name} 无法移除。{reason or item.status}")


def snap_revision(item):
    _check_target(item)
    root = Path("/snap") / item.name
    target = (root / "current").resolve(strict=True)
    if (target.parent != root or not re.fullmatch(r"x?\d+", target.name)
            or not (target / "meta/snap.yaml").is_file() or not os.access(SNAP, os.X_OK)
            or snap_item(item.name).version != item.version):
        raise ValueError(f"{item.name} 的 Snap 安装信息已变化，请刷新清单。")
    return target.name


def _deb_command(debs, purge, dpkg=False, simulate=False):
    if dpkg:
        # dpkg parses --no-act after --remove as a package name, not an option.
        return (["/usr/bin/dpkg"] + (["--no-act"] if simulate else [])
                + ["--purge" if purge else "--remove"] + [p.name for p in debs])
    targets = []
    for p in debs:
        # APT interprets trailing +/- as a per-package install/remove override.
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", p.arch):
            raise ValueError("无法确认软件包架构。")
        targets.append(p.name + ":" + p.arch if p.name.endswith(("+", "-")) else p.name)
    return [APT, "-s" if simulate else "-y", "--no-download", "-o", "Dpkg::Use-Pty=0",
            "-o", "APT::Get::AutomaticRemove=false", "-o", "APT::Get::Allow-Change-Held-Packages=false",
            "-o", "APT::Get::Allow-Remove-Essential=false", "purge" if purge else "remove", "--", *targets]


def _simulate(args):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=90,
                          env=dict(os.environ, LC_ALL="C", LANGUAGE="C"))


def _check_deb(item, current):
    _check_target(item)
    now = current.get(item.name)
    if (not now or (now.version, now.arch, now.manual) != (item.version, item.arch, item.manual)
            or not item.version):
        raise ValueError(f"{item.name} 的版本、架构或安装标记已变化，请刷新清单。")
    _check_target(now)


def _deb_preview(plan, debs, deb_index):
    current = read_debs([])
    for item in debs:
        _check_deb(item, current)
    plan.log += "\nDEB · " + ("同时清除系统配置" if plan.purge else "保留系统配置") + "\n"
    plan.log += "\n".join(f"  {p.name}  {p.version}  {'、'.join(p.apps)}" for p in debs) + "\n"
    result = _simulate(_deb_command(debs, plan.purge, simulate=True))
    raw = result.stdout.strip()
    eligible = (result.returncode != 0 and all(p.manual and p.apps for p in debs)
                and any(key in raw.lower() for key in ("unmet dependencies", "fix-broken", "broken packages")))
    if plan.single:
        if not eligible:
            raise ValueError("dpkg 备选方案仅适用于 APT 依赖冲突且所有目标均为手动安装的桌面包。")
        result = _simulate(_deb_command(debs, plan.purge, dpkg=True, simulate=True))
        plan.log += "\ndpkg 模拟 · 仅移除上述 DEB 包，仍检查依赖，原有 APT 冲突不会自动修复。\n"
        plan.log += result.stdout.strip() or f"dpkg 退出码 {result.returncode}"
        if result.returncode:
            raise ValueError("dpkg 检查未通过，未执行卸载。")
        plan.affected = [p.name for p in debs]
        return
    plan.log += "\nAPT 合并模拟\n" + raw
    if result.returncode:
        plan.dependency_error = eligible
        raise ValueError("APT 存在依赖冲突，可另行检查 dpkg 方案。" if eligible
                         else "APT 无法生成卸载计划，请查看详细输出。")
    affected = {}
    for action, name in re.findall(r"^(Remv|Purg|Inst|Conf)\s+(\S+)", raw, re.MULTILINE):
        if action in ("Inst", "Conf"):
            raise ValueError(f"计划还会安装或配置 {name}，已停止操作。")
        if action == "Purg" and not plan.purge:
            raise ValueError("计划包含未经选择的清除配置操作。")
        associated = deb_index.get(name)
        if not associated:
            raise ValueError(f"无法核对受影响的软件包 {name}，请刷新清单。")
        _check_deb(associated, current)
        affected[associated.name] = associated
    if not all(p.name in affected for p in debs):
        raise ValueError("卸载计划缺少部分目标，请刷新后重试。")
    # Reject malformed output, extra installs, upgrades, downgrades or reinstalls.
    summary = re.findall(r"^0 upgraded, 0 newly installed, (\d+) to remove and \d+ not upgraded\.\s*$",
                         raw, re.MULTILINE)
    if summary != [str(len(affected))]:
        raise ValueError("无法确认 APT 只会移除已列出的软件包，已停止操作。")
    plan.affected = list(affected)
    direct = {p.name for p in debs}
    extra = [p for p in affected.values() if p.name not in direct]
    if extra:
        plan.log += "\n\n连带移除\n" + "\n".join(f"  {p.name}  {p.version}  {p.title}" for p in extra)


def preview(items, purge, deb_index, use_dpkg=False):
    items = list({p.key: p for p in items}.values())
    debs = [p for p in items if p.source == "deb"]
    snaps = [p for p in items if p.source == "snap"]
    plan = Plan(items, bool(debs and purge), single=use_dpkg)
    try:
        if not items or (use_dpkg and not debs):
            raise ValueError("未选择可操作的软件包。")
        for item in items:
            _check_target(item, len(items) > 1)
        plan.log = f"已选 {len(items)} 项，DEB {len(debs)} 项，Snap {len(snaps)} 项。\n"
        if snaps:
            plan.log += "先执行 DEB 组，再逐项处理 Snap。失败或取消即停止，已完成的操作无法自动撤销。\n"
            plan.log += "\nSnap 目标 · 移除所列应用的全部修订版，快照取决于系统设置。\n"
            for item in snaps:
                rev = plan.revisions[item.name] = snap_revision(item)
                plan.log += f"  {item.name}  {item.version}  当前修订号 {rev}\n"
        if debs:
            _deb_preview(plan, debs, deb_index)
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as error:
        plan.block = str(error)
        plan.log += "\n\n" + plan.block
    return plan


def authorization_problem():
    """Check common exec restrictions without starting pkexec or prompting the user."""
    try:
        status = Path("/proc/self/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        status = ""
    if re.search(r"^NoNewPrivs:[ \t]+1\s*$", status, re.M):
        return ("此窗口禁止请求管理员权限（NoNewPrivs=1）。请关闭此窗口，"
                "从 Ubuntu 应用菜单重新打开「Ubuntu 软件卸载器」。")
    try:
        info = os.stat(POLKIT)
        if not stat.S_ISREG(info.st_mode) or not os.access(POLKIT, os.X_OK):
            return "无法执行系统授权工具 pkexec，请检查系统的 PolicyKit 安装。"
        if os.statvfs(POLKIT).f_flag & os.ST_NOSUID:
            return "当前环境的挂载选项 nosuid 禁止 pkexec 获取权限。请从 Ubuntu 桌面启动。"
        if info.st_uid != 0 or not info.st_mode & stat.S_ISUID:
            return "当前环境中的 pkexec 属主或授权标记异常，请联系系统管理员检查 PolicyKit。"
    except OSError as error:
        return f"无法访问系统授权工具 pkexec。{error}"
    return ""


def require_authorization_support():
    problem = authorization_problem()
    if problem:
        raise RuntimeError(problem)


def authorization_failure(code):
    if code == 126:
        return "已取消系统授权。"
    if code == 127:
        return authorization_problem() or (
            "系统授权或命令启动失败（退出码 127）。请查看日志，并确认桌面的系统授权服务可用。")
    return f"系统命令未完成，退出码 {code}。请查看日志。"


def execute(plan, deb_index, emit):
    """Return only selected items in fully successful groups. No automatic retries."""
    completed = []
    try:
        if plan.block or not plan.items:
            raise ValueError(plan.block or "没有可执行的目标。")
        require_authorization_support()
        fresh = preview(plan.items, plan.purge, deb_index, plan.single)
        if fresh.block or fresh != plan:
            raise RuntimeError(fresh.block or "卸载计划已变化，请刷新列表后重新预览。")
        debs = [p for p in fresh.items if p.source == "deb"]
        groups = ([debs] if debs else []) + [[p] for p in fresh.items if p.source == "snap"]
        for index, group in enumerate(groups, 1):
            first = group[0]
            if first.source == "snap":
                if snap_revision(first) != fresh.revisions[first.name]:
                    raise RuntimeError(f"{first.name} 的 Snap 修订号已变化，请重新预览。")
                command = [SNAP, "remove", first.name]
            else:
                command = _deb_command(group, fresh.purge, fresh.single)
            title = SOURCES[first.source] + " · " + "、".join(p.name for p in group)
            emit(f"\n[{index}/{len(groups)}] {title}\n正在请求系统授权…\n")
            with subprocess.Popen([POLKIT, *command], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  encoding="utf-8", errors="replace", bufsize=1) as process:
                for line in process.stdout:
                    emit(line)
                code = process.wait()
            if code:
                reason = authorization_failure(code)
                emit(f"{title} · {reason}请刷新核对本组实际状态。\n")
                return code, completed, f"{reason}已停止后续操作。已完成 {len(completed)}/{len(plan.items)} 项。"
            completed.extend(group)
            emit(f"{title} · 已完成\n")
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as error:
        emit(f"\n已中止。{error}\n")
        return 1, completed, f"已完成 {len(completed)}/{len(plan.items)} 项。{error}"
    return 0, completed, f"已卸载所选的 {len(completed)} 项。"


LIGHT = dict(bg="#ffffff", rail="#f5f6fa", item="#f8f9fc", ink="#1c2133", secondary="#565f76",
             mute="#677189", border="#e5e7ef", hover="#f0f1f7", accent="#5845cb", strong="#4938bc",
             tint="#eeebff", selected="#f0eeff", edge="#d9d3ff", green="#237556", mint="#e4f5ee",
             warn="#99500b", amber="#fff2df", red="#b22b3a", danger="#c63644", shadow="#edf0f5")
DARK = dict(bg="#20222d", rail="#1a1c25", item="#292c39", ink="#f2f3fb", secondary="#c3c7d9",
            mute="#a3aac0", border="#363a4b", hover="#303445", accent="#b8acff", strong="#d2c9ff",
            tint="#393456", selected="#35314e", edge="#504872", green="#8fdfb8", mint="#1e3f35",
            warn="#ffc889", amber="#48341f", red="#ffa0ab", danger="#b93144", shadow="#292c39")

STYLE = """
window, dialog, headerbar, tooltip, menu, popover {
  font-family: "Noto Sans CJK SC", "Ubuntu", sans-serif; font-size: 10.5pt;
}
window, dialog, headerbar, menu, popover, .canvas, scrolledwindow, viewport {
  background-image: none; background-color: @bg; color: @ink;
}
headerbar, headerbar:backdrop {
  border: none; border-bottom: 1px solid @border; box-shadow: none;
  background: @bg; color: @ink; padding: 7px 14px; min-height: 48px;
}
headerbar button.titlebutton { padding: 4px; min-width: 20px; min-height: 20px; }
headerbar button.titlebutton:not(.close), headerbar button.titlebutton:not(.close) image {
  color: @secondary; -gtk-icon-shadow: none; opacity: 1;
}
headerbar button.titlebutton:not(.close):hover { background: @hover; }
headerbar .title { margin: 0; padding: 0; }
label, image { text-shadow: none; }
.heading { font-size: 16pt; font-weight: 700; letter-spacing: 0.2px; }
.brand { font-size: 12pt; font-weight: 700; }
.em { font-weight: 600; }
.secondary { color: @secondary; }
.hint { font-size: 9.5pt; color: @mute; }
.small { font-size: 9pt; }
.subhead { color: @mute; font-size: 9pt; font-weight: 600; }
.rail { background: @rail; border-right: 1px solid @border; }
.rail scrolledwindow, .rail viewport, .nav-area { background: @rail; }
.details { border-left: 1px solid @border; background-color: @bg; }
.rule { background: @border; min-height: 1px; min-width: 1px; border: none; }
button:not(.titlebutton), button:not(.titlebutton):backdrop {
  background-image: none; background-color: transparent; color: @secondary;
  box-shadow: none; border: 1px solid transparent; border-radius: 9px;
  padding: 6px 10px; min-width: 0; min-height: 20px; text-shadow: none;
  -gtk-icon-shadow: none; outline-color: @accent; outline-offset: -2px;
}
button:not(.titlebutton):hover, button:not(.titlebutton):active { background: @hover; color: @ink; }
button.icon { padding: 7px; min-height: 18px; min-width: 18px; }
button.flatbox { background: @bg; border-color: @border; color: @ink; }
button.nav { padding: 7px 11px; color: @secondary; }
button.nav.active, button.nav.active:hover { background: @tint; color: @strong; font-weight: 600; }
.ncount { font-size: 9.5pt; }
button.primary, button.primary:backdrop { background: #6050d8; color: white; font-weight: 600; padding: 10px 14px; }
button.primary:hover { background: #5241c9; color: white; }
button.danger, button.danger:hover { background: @danger; color: white; font-weight: 600; }
button:not(.titlebutton):disabled { opacity: 0.5; }
button.linktext, button.linktext:hover { color: @accent; font-weight: 500; }
button.batchmode, button.batchmode:hover { background: @tint; color: @strong; border-color: @edge; }
button.scan, button.scan:hover { color: @strong; background: @tint; padding: 9px 12px; }
.upgrade-row { padding: 12px 10px; border-bottom: 1px solid @border; }
.upgrade-row:hover { background: @item; }
.upgrade-version { color: @green; font-size: 10pt; font-weight: 600; }
.update-logo { color: @strong; background: @tint; padding: 11px; border-radius: 12px; }
.batchbar { background: @tint; border-top: 1px solid @edge; }
.batch-title { font-weight: 600; color: @strong; }
.selectionrow { border-bottom: 1px solid @border; padding: 9px 0; }
.summary-total { font-size: 17pt; font-weight: 700; color: @strong; }
.source-detail { font-size: 9.5pt; color: @secondary; }
.scanrow { padding: 12px 8px; border-bottom: 1px solid @border; }
.scanrow:hover { background: @item; }
.scanrow checkbutton:disabled { opacity: 0.4; }
.origin { color: @strong; font-size: 9pt; }
.scope { color: @mute; font-size: 9.5pt; }
.saved { background-color: @mint; color: @green; padding: 9px 12px; border-radius: 8px; }
.scan-list, .scan-list row { background-color: @bg; color: @ink; }
button.smallcontrol { padding: 4px 7px; }
button.smallcontrol label { font-size: 9.5pt; }
entry.search { border-radius: 11px; background: @rail; border: 1px solid @border;
  box-shadow: none; padding: 0 12px; min-height: 38px; color: @ink; caret-color: @accent; }
entry.search:focus { background: @bg; border-color: @accent; box-shadow: 0 0 0 2px @tint; }
entry.search image { color: @mute; }
entry.search selection, textview text selection, label selection { background: #6554d6; color: white; }
list.catalog, list.catalog:backdrop { background: @bg; color: @ink; }
list.catalog row { border: 1px solid transparent; border-radius: 11px; background: @bg;
  color: @ink; margin: 1px 10px; padding: 10px 12px; outline-offset: -2px; outline-color: @accent; }
list.catalog row:hover { background: @item; }
list.catalog row:selected, list.catalog row:selected:backdrop { background: @selected; border-color: @edge; color: @ink; }
list.catalog row:selected .rowtitle { color: @strong; }
.rowtitle { font-size: 11pt; font-weight: 600; }
.rowmeta { font-size: 9.5pt; color: @mute; }
.space { color: @secondary; font-size: 10pt; }
.chip, .ok, .warn { border-radius: 7px; font-size: 9pt; padding: 3px 8px; font-weight: 500; }
.chip { background: @tint; color: @strong; }
.ok { background: @mint; color: @green; }
.warn { background: @amber; color: @warn; }
.issue { color: @warn; }
.info { background: @item; color: @secondary; border-radius: 10px; padding: 12px; }
.notice { background: @amber; color: @warn; border-radius: 10px; padding: 12px; }
.splash { color: @accent; background: @tint; border-radius: 22px; padding: 18px; }
.label-value { font-size: 10pt; color: @ink; font-weight: 500; }
.empty { color: @mute; }
progressbar trough { min-height: 6px; border: 0; border-radius: 5px; background: @border; }
progressbar progress { min-height: 6px; border: 0; border-radius: 5px; background: #7766e6; }
checkbutton, checkbutton:hover { color: @ink; background: transparent; }
checkbutton check { border-radius: 4px; box-shadow: none; }
checkbutton check:checked, checkbutton check:indeterminate { background: #6050d8; color: white; border-color: #6050d8; }
list.catalog checkbutton:disabled { opacity: 0.32; }
textview, textview text { background: @item; color: @ink; font-size: 9.5pt; }
scrollbar, scrollbar trough { background: transparent; border: none; }
scrollbar slider { background: @border; min-width: 6px; border: none; border-radius: 10px; }
scrollbar slider:hover { background: @mute; }
menuitem, modelbutton { color: @ink; background: @bg; }
menuitem:hover, modelbutton:hover { background: @tint; color: @strong; }
"""


def styled(widget, *classes):
    for name in classes:
        widget.get_style_context().add_class(name)
    return widget


def inset(widget, x=0, top=0, bottom=None):
    widget.set_margin_start(x)
    widget.set_margin_end(x)
    widget.set_margin_top(top)
    widget.set_margin_bottom(top if bottom is None else bottom)
    return widget


def box(vertical=False, gap=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
                   spacing=gap)


def add(parent, widget, expand=False):
    parent.pack_start(widget, expand, expand, 0)
    return widget


def label(text="", *classes, align=0, clip=False, wrap=False):
    node = styled(Gtk.Label(label=text, xalign=align), *classes)
    if clip:
        node.set_ellipsize(Pango.EllipsizeMode.END)
        node.set_width_chars(1)
    if wrap:
        node.set_line_wrap(True)
        node.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        node.set_max_width_chars(24)
    return node


def symbol(name, size=16):
    image = Gtk.Image.new_from_icon_name(name, Gtk.IconSize.MENU)
    image.set_pixel_size(size)
    return image


def button(icon, text, callback, *classes, tip=""):
    widget = styled(Gtk.Button(), *classes)
    content = box(gap=8)
    content.set_halign(Gtk.Align.CENTER)
    widget.add(content)
    if icon:
        add(content, symbol(icon))
    if text:
        add(content, label(text))
    if tip:
        widget.set_tooltip_text(tip)
        widget.get_accessible().set_name(tip)
    widget.connect("clicked", lambda _: callback())
    return widget


def line():
    return styled(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), "rule")


def scroll(child):
    scroller = Gtk.ScrolledWindow()
    scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroller.add(child)
    return scroller


def mark(size, scale):
    loader = GdkPixbuf.PixbufLoader.new_with_type("svg")
    loader.set_size(size * scale, size * scale)
    loader.write(BRAND)
    loader.close()
    return loader.get_pixbuf()


@lru_cache(maxsize=220)
def artwork(icon, size, scale):
    px = size * scale
    if icon:
        try:
            if os.path.isabs(icon) and os.path.isfile(icon):
                return GdkPixbuf.Pixbuf.new_from_file_at_scale(icon, px, px, True)
            if "/" not in icon:
                return Gtk.IconTheme.get_default().load_icon_for_scale(
                    re.sub(r"\.(svg|png|xpm)$", "", icon), size, scale, Gtk.IconLookupFlags.FORCE_SIZE)
        except (GLib.Error, OSError, ValueError):
            pass
    return None


def picture(widget, icon, size, scale):
    pixbuf = artwork(icon, size, scale)
    if pixbuf is not None:
        widget.set_from_surface(Gdk.cairo_surface_create_from_pixbuf(pixbuf, scale, None))
    else:
        widget.set_from_icon_name("package-x-generic-symbolic", Gtk.IconSize.DIALOG)
        widget.set_pixel_size(round(size * .72))
        styled(widget, "empty")
    widget.set_size_request(size, size)


def background(task, complete, failed):
    def worker():
        try:
            result = task()
        except Exception as error:
            GLib.idle_add(failed, str(error))
        else:
            GLib.idle_add(complete, result)
    threading.Thread(target=worker, daemon=True).start()


class ScanDialog:
    """Inspect candidates first. Cleaning always has its own confirmation."""

    def __init__(self, app, targets):
        self.app = app
        self.targets = targets
        self.stopped = threading.Event()
        self.running = False
        self.moving = False
        self.closed = False
        self.chosen = {}
        self.active_keys = {i.key for i in app.items}
        self.inspect = bool(targets and any(p.key in self.active_keys for p in targets))
        self.title = "关联文件" if self.inspect else "卸载残留"
        self.dialog, content = app._dialog(self.title)
        self.dialog.set_default_size(775, 565)
        self.dialog.connect("delete-event", self._delete)
        self.dialog.connect("response", lambda *_: self._close())
        self.dialog.connect("destroy", self._destroyed)
        header = add(content, box(gap=12))
        add(header, styled(symbol("folder-saved-search-symbolic", 26), "origin"))
        heading = add(header, box(True, 3), True)
        scope = ("已卸载的软件" if targets is None else
                 targets[0].title if len(targets) == 1 else f"{len(targets)} 个软件")
        self.heading = add(heading, label(self.title + "  ·  " + scope, "brand", clip=True))
        self.subtitle = add(heading, label("", "hint", clip=True))
        self.again = add(header, button("view-refresh-symbolic", "重新扫描", self._start, "flatbox"))
        self.notice = add(content, label("", "info", "small", wrap=True))
        self.notice.set_max_width_chars(75)
        self.stack = add(content, Gtk.Stack(), True)
        self.stack.set_homogeneous(False)
        progress = box(True, 14)
        progress.set_valign(Gtk.Align.CENTER)
        self.spinner = add(progress, Gtk.Spinner())
        self.spinner.set_size_request(28, 28)
        self.progress = add(progress, label("", "secondary", align=.5))
        self.stack.add_named(progress, "working")
        self.results = box(True)
        self.scroller = scroll(self.results)
        self.stack.add_named(self.scroller, "rows")
        empty = box(True, 12)
        empty.set_valign(Gtk.Align.CENTER)
        add(empty, styled(symbol("folder-saved-search-symbolic", 42), "empty"))
        self.empty_label = add(empty, label("", "brand", align=.5))
        self.empty_note = add(empty, label("", "hint", align=.5, wrap=True))
        self.empty_note.set_max_width_chars(64)
        self.stack.add_named(empty, "empty")
        add(content, line())
        footer = add(content, box(gap=10))
        self.total = add(footer, label("", "hint", clip=True), True)
        self.notes_button = add(footer, button("dialog-information-symbolic", "详情", self._notes, "flatbox"))
        self.exit_button = add(footer, button("", "关闭", self._close, "flatbox"))
        self.trash = add(footer, button("user-trash-symbolic", "移至回收站", self._confirm, "primary"))
        self.dialog.show_all()
        self._start()

    def _destroyed(self, *_):
        self.closed = True
        self.stopped.set()

    def _delete(self, *_):
        self._close()
        return True

    def _close(self):
        if self.running:
            self.stopped.set()
            self.exit_button.set_sensitive(False)
            self.progress.set_text("正在停止，请稍候…")
            return
        self.dialog.destroy()

    def _state(self, running, moving=False):
        self.running, self.moving = running, moving
        self.exit_button.get_child().get_children()[0].set_text("停止" if running else "关闭")
        self.exit_button.set_sensitive(True)
        self.again.set_sensitive(not running)
        self.trash.set_sensitive(False)
        self.trash.set_visible(not self.inspect)
        self.notes_button.hide()
        if running:
            self.stopped.clear()
            self.chosen.clear()
            self.total.set_text("")
            self.spinner.start()
            self.stack.set_visible_child_name("working")
            self.progress.set_text("正在复核归属和文件变化…" if moving else "正在核对安装记录和目录大小…")
        else:
            self.spinner.stop()

    def _start(self, message=""):
        if self.running:
            return
        self.message = message
        self._state(True)
        self.subtitle.set_text("正在读取本机记录")
        if self.inspect:
            self.notice.set_text("软件仍在安装清单中。这里仅显示关联文件的位置和大小，不提供清理。")
        else:
            self.notice.set_text("默认不勾选任何文件。仅能选择确认已卸载且归属明确的专用目录。"
                                 "系统配置、个人数据及共享目录只供查看。")

        def collect():
            current, notes = catalog()
            if self.stopped.is_set():
                return [], [], False
            rows, warnings = scan_residues(self.targets, current, self.stopped)
            return rows, notes + warnings, bool(current and not notes)
        background(collect, self._show, self._error)

    def _error(self, error):
        if self.closed:
            return
        self._state(False)
        self.notes = [error]
        self.notes_button.show()
        self.subtitle.set_text("未完成，请查看详情")
        self.stack.set_visible_child_name("empty")
        self.empty_label.set_text("操作未完成")
        self.empty_note.set_text("请重新扫描，核对当前文件状态。")

    def _show(self, result):
        if self.closed:
            return
        self._state(False)
        if self.stopped.is_set():
            self.dialog.destroy()
            return
        rows, self.notes, reliable = result
        for child in self.results.get_children():
            child.destroy()
        self.notes_button.set_visible(bool(self.notes))
        can_choose = not self.inspect and reliable
        if not reliable:
            self.notice.set_text("软件清单不完整，无法确认文件归属。所有结果只供查看。")
        count = sum(not row.reason for row in rows) if can_choose else 0
        self.subtitle.set_text(f"共 {len(rows)} 项，已统计 {human_size(sum(row.size or 0 for row in rows))}"
                               + ("，部分大小未知" if any(row.size is None for row in rows) else ""))
        if not rows:
            self.stack.set_visible_child_name("empty")
            self.empty_label.set_text("未发现匹配的文件")
            self.empty_note.set_text("已检查可识别的缓存、配置和应用数据。自定义路径或未登记的文件可能未被识别。")
        else:
            for row in rows:
                self._row(row, can_choose)
            self.results.show_all()
            self.stack.set_visible_child_name("rows")
            self.scroller.get_vadjustment().set_value(0)
        self.trash.set_visible(bool(count))
        self.idle_label = self.message or (f"可选择 {count} 项，当前未选择" if count else "结果仅供查看")
        self.total.set_text(self.idle_label)
        self.total.set_tooltip_text(self.idle_label)
        if self.message:
            self.notice.set_text(self.message)

    def _row(self, row, can_choose):
        body = add(self.results, styled(box(gap=10), "scanrow"))
        if can_choose and not row.reason and row.identity:
            check = add(body, Gtk.CheckButton())
            check.set_tooltip_text("选择 " + str(row.path))
            check.get_accessible().set_name(str(row.path))
            check.connect("toggled", self._choose, row)
        else:
            lock = add(body, styled(symbol("changes-prevent-symbolic"), "empty"))
            lock.set_size_request(22, -1)
        center = add(body, box(True, 4), True)
        info = add(center, box(gap=9))
        add(info, label(row.kind, "chip" if not row.reason and can_choose else "hint"))
        add(info, label(row.title, "em", clip=True), True)
        add(info, label(human_size(row.size), "space", align=1))
        path = add(center, label(str(row.path), "secondary", "small", wrap=True))
        path.set_max_width_chars(62)
        path.set_selectable(True)
        reason = "  ·  ".join(filter(None, (row.evidence, row.reason)))
        detail = add(center, label(reason, "hint", wrap=True))
        detail.set_max_width_chars(62)
        add(body, button("folder-symbolic", "", lambda: self._open(row.path), "icon", tip="打开上级目录"))

    def _open(self, path):
        try:
            Gtk.show_uri_on_window(self.dialog, path.parent.as_uri(), Gtk.get_current_event_time())
        except (GLib.Error, ValueError) as error:
            self._report("无法打开目录", str(error))

    def _report(self, title, message):
        popup, content = self.app._dialog(title)
        popup.set_transient_for(self.dialog)
        self.app._text(content, message)
        self.app._copy_button(content, message)
        popup.add_button("关闭", Gtk.ResponseType.CLOSE)
        popup.show_all()
        popup.run()
        popup.destroy()

    def _notes(self):
        self._report("扫描详情", "\n".join(self.notes))

    def _choose(self, check, row):
        if check.get_active() and not row.reason:
            self.chosen[row.path] = row
        else:
            self.chosen.pop(row.path, None)
        size = human_size(sum(r.size or 0 for r in self.chosen.values()))
        self.total.set_text(f"已选 {len(self.chosen)} 项，合计 {size}" if self.chosen else self.idle_label)
        self.trash.set_sensitive(bool(self.chosen))

    def _confirm(self):
        rows = list(self.chosen.values())
        if not rows or self.running or self.inspect or any(row.reason or not row.identity for row in rows):
            return
        dialog, content = self.app._dialog("确认移至回收站")
        dialog.set_transient_for(self.dialog)
        add(content, label(f"将 {len(rows)} 个目录及其内容移至回收站", "brand"))
        warning = add(content, label("移动配置可能重置后续安装时的偏好。可从回收站恢复，清空回收站后才会释放磁盘空间。",
                                     "notice", wrap=True))
        warning.set_max_width_chars(58)
        self.app._text(content, "\n\n".join(f"{r.title}  ·  {r.kind}  ·  {human_size(r.size)}\n{r.path}"
                                               for r in rows))
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        styled(dialog.add_button("确认移至回收站", Gtk.ResponseType.OK), "danger")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.show_all()
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return
        self._state(True, True)
        self.subtitle.set_text("正在检查所选目录")
        background(lambda: trash_residues(rows, self.targets, self.stopped), self._moved, self._error)

    def _moved(self, result):
        if self.closed:
            return
        self._state(False)
        count, notes = result
        text = ("已停止。" if self.stopped.is_set() else "") + f"已将 {count} 项移到回收站。"
        self.app._status(text)
        if notes:
            self._report("清理结果", text + "\n\n" + "\n".join(notes))
        if self.stopped.is_set():
            self.dialog.destroy()
        else:
            self._start(text)


@dataclass(frozen=True)
class Upgrade:
    item: Item
    version: str
    download: Optional[int] = None
    revision: str = ""
    installed_revision: str = ""
    blocked: str = ""
    digest: str = ""


def _download_size(rows):
    sizes = [r.download for r in rows if r.download is not None]
    if not rows:
        return "0 B"
    if not sizes:
        return "待确认"
    return ("至少 " if len(sizes) < len(rows) else "") + human_size(sum(sizes))


def deb_upgrade_command(rows, simulate=False):
    targets = []
    for r in rows:
        p = r.item
        if (p.source != "deb" or p.restriction or r.blocked or p.manual is not True
                or not DEB_NAME.fullmatch(p.name) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", p.arch)
                or not re.fullmatch(r"[0-9][a-zA-Z0-9.+:~\-]*", r.version)):
            raise ValueError("无法确认更新目标或版本。")
        name = p.name.partition(":")[0]
        targets.append(name + (":" + p.arch if p.arch != "all" else "") + "=" + r.version)
    if not targets:
        raise ValueError("没有可更新的软件包。")
    return [APT, "-s" if simulate else "-y", "--only-upgrade", "--no-remove",
            "--no-install-recommends", "-o", "APT::Get::AutomaticRemove=false",
            "-o", "APT::Get::AllowUnauthenticated=false", "-o", "APT::Get::Allow-Downgrades=false",
            "-o", "APT::Get::Allow-Change-Held-Packages=false", "-o", "Dpkg::Use-Pty=0",
            "-o", "Dpkg::Options::=--force-confold", "-o", "APT::Keep-Downloaded-Packages=false",
            *([] if simulate else ["-o", "APT::Status-Fd=1"]), "install", "--", *targets]


# python-apt shares its configuration between threads. Do not change either
# on-disk binary cache while listing updates or rechecking a proposed plan.
_DEB_UPDATE_LOCK = threading.Lock()


@contextmanager
def _update_cache():
    with _DEB_UPDATE_LOCK:
        import apt
        import apt_pkg
        keys = ("Dir::Cache::pkgcache", "Dir::Cache::srcpkgcache")
        saved = {k: apt_pkg.config.find(k) for k in keys}
        try:
            for key in keys:
                apt_pkg.config.set(key, "")
            with apt.Cache(memonly=True) as cache:
                yield cache
        finally:
            for key, value in saved.items():
                apt_pkg.config.set(key, value)


def deb_updates(items, unavailable=None):
    """Read policy candidates from existing APT indexes, without a refresh."""
    selected = [p for p in items if p.source == "deb" and not p.protected_app]
    if not selected:
        return [], []
    rows, notes = [], []
    try:
        with _update_cache() as cache:
            import apt_pkg
            if cache.broken_count:
                notes.append("APT 发现已有依赖问题。可在预览中核对独立更新方案，不会自动修复或移除软件。")
            for p in selected:
                base = p.name.partition(":")[0]
                key = base if p.arch == "all" else base + ":" + p.arch
                pkg = cache.get(key)
                if not pkg or not p.version:
                    continue
                old, new = pkg.installed, pkg.candidate
                if not old or not new or not new.downloadable or not new.uri:
                    if unavailable is not None and p.origin == "user":
                        unavailable.append(f"{p.title}  ·  {p.name}" if p.title != p.name else p.name)
                    continue
                if apt_pkg.version_compare(new.version, p.version) <= 0:
                    continue
                if not new.origins or not new.origins[0].trusted or not re.fullmatch(
                        r"[a-f0-9]{64}", new.record.get("SHA256", "")):
                    notes.append(f"{p.name} 的候选版本没有可信软件源，已跳过。")
                    continue
                reason = ""
                if p.issue or pkg.is_now_broken:
                    reason = "软件包状态或依赖异常，请先单独处理。"
                elif p.locked or pkg.essential:
                    reason = "此包被锁定、受系统保护或已登记待移除。"
                elif not p.manual or pkg.is_auto_installed:
                    reason = "自动依赖或无法确认手动安装标记。"
                elif (old.version, old.architecture) != (p.version, p.arch):
                    reason = "已安装的版本或架构发生变化，请刷新清单。"
                elif new.architecture != p.arch:
                    reason = "候选版本的架构发生变化，需要单独核对。"
                rows.append(Upgrade(p, new.version, download=new.size or None, blocked=reason,
                                    digest=new.record["SHA256"]))
    except ImportError:
        return [], ["找不到系统 python3-apt，未检查 DEB 更新。"]
    except (OSError, SystemError, ValueError, LookupError, RuntimeError) as exc:
        return [], ["无法读取 APT 软件索引。" + str(exc)]
    return rows, notes


def deb_update_preview(rows, separate=False):
    """Accept only an exact upgrade and configuration of each selected DEB."""
    rows = list(rows)
    if not rows or len({r.item.name for r in rows}) != len(rows):
        raise ValueError("DEB 更新目标为空或包含重复软件包。")
    current = read_debs([])
    for row in rows:
        p = row.item
        if (p.source != "deb" or not DEB_NAME.fullmatch(p.name) or row.blocked
                or p.restriction or p.manual is not True):
            raise ValueError(f"{p.name} 不可更新。{row.blocked or p.restriction}")
        now = current.get(p.name)
        if (not now or now.restriction or (now.version, now.arch, now.manual) !=
                (p.version, p.arch, p.manual)):
            raise ValueError(f"{p.name} 的安装状态或版本已变化，请刷新软件清单。")
    pending = [p.name for p in current.values() if p.issue]
    fresh, notes = deb_updates(current[row.item.name] for row in rows)
    candidates = {r.item.name: r for r in fresh}
    aliases = {}
    for row in rows:
        p = row.item
        check = candidates.get(p.name)
        if not check or check.blocked or (check.version, check.download, check.digest) != (
                row.version, row.download, row.digest):
            detail = check.blocked if check else "\n".join(notes)
            raise ValueError(f"{p.name} 的更新版本或来源已变化，请重新检查更新。\n" + detail)
        base = p.name.partition(":")[0]
        aliases[base + ":" + p.arch] = row
        if p.arch in ("all", native_arch()):
            aliases[base] = row
            aliases[base + ":" + native_arch()] = row
    if separate:
        if not pending:
            raise ValueError("系统包状态已变化，请重新预览。")
        return independent_plan(rows, current, pending)
    if pending:
        raise ValueError("以下安装未完成，不能直接执行常规 APT 更新。\n" + "、".join(pending[:12]))
    result = _simulate(deb_upgrade_command(rows, simulate=True))
    raw = result.stdout.strip()
    if result.returncode:
        raise ValueError("APT 未通过依赖检查。未执行更新或自动修复。\n\n" + raw)
    seen = {"Inst": set(), "Conf": set()}
    for line in raw.splitlines():
        if not re.match(r"^(?:Inst|Conf|Remv|Purg)\b", line):
            continue
        if line.startswith(("Remv", "Purg")):
            raise ValueError("更新将移除软件包，已停止。\n" + line)
        match = re.match(r"^(Inst|Conf)\s+(\S+)(?:\s+\[([^\]]+)\])?\s+\(([^\s)]+)(?:\s|\))", line)
        if not match:
            raise ValueError("无法核对 APT 操作，已停止。\n" + line)
        action, name, old, new = match.groups()
        row = aliases.get(name)
        if not row:
            raise ValueError(f"更新会更改未选择的包 {name}，已停止。\n" + line)
        p = row.item
        if ((action == "Inst" and old != p.version) or
                (action == "Conf" and (old or p.name not in seen["Inst"])) or
                new != row.version or p.name in seen[action]):
            raise ValueError("APT 的版本或操作与所选计划不一致，已停止。\n" + line)
        seen[action].add(p.name)
    totals = re.findall(r"^(\d+) upgraded, 0 newly installed, 0 to remove and \d+ not upgraded\.\s*$",
                        raw, re.MULTILINE)
    if totals != [str(len(rows))] or any(names != set(candidates) for names in seen.values()):
        raise ValueError("无法确认 APT 仅升级选定的软件包，已停止。\n\n" + raw)
    return "DEB · 仅升级已选择的软件包，保留已修改的配置\n\n" + raw


def _snap_update_result(endpoint, deadline):
    """Read snapd's JSON equivalent of refresh --list / list over its local socket."""
    import http.client
    import socket

    class SnapConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect("/run/snapd.socket")

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("Snap 更新检查超时，请稍后重试。")
    connection = SnapConnection("localhost", timeout=remaining)
    try:
        connection.request("GET", endpoint, headers={"Accept": "application/json"})
        with connection.getresponse() as response:
            status = response.status
            raw = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("Snap 更新检查超时，请稍后重试。")
                if connection.sock is not None:
                    connection.sock.settimeout(remaining)
                chunk = response.read1(65536)
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > 16 * 1024 * 1024:
                    raise ValueError("snapd 返回的数据过大。")
        result = json.loads(raw)
    except socket.timeout as exc:
        raise ValueError("Snap 更新检查超时，请稍后重试。") from exc
    except (OSError, http.client.HTTPException, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"无法读取 snapd 的更新信息。{exc}") from exc
    finally:
        connection.close()
    data = result.get("result") if isinstance(result, dict) else None
    if status != 200 or not isinstance(data, list) or result.get("type") != "sync":
        message = data.get("message", "") if isinstance(data, dict) else ""
        raise ValueError(f"snapd 查询失败（HTTP {status}）。{str(message)[:250]}")
    if any(not isinstance(p, dict) or not isinstance(p.get("name"), str) for p in data):
        raise ValueError("snapd 的返回格式无法识别。")
    return data


def snap_updates(items):
    wanted = {i.name: i for i in items if i.source == "snap" and not i.protected_app
              and SNAP_NAME.fullmatch(i.name)}
    if not wanted:
        return [], []
    deadline = time.monotonic() + 24
    try:
        offered = [p for p in _snap_update_result("/v2/find?select=refresh", deadline)
                   if p["name"] in wanted]
        if not offered:
            return [], []
        if len({p["name"] for p in offered}) != len(offered):
            return [], ["Snap 返回多个同名候选版本，请在系统商店中核对。"]
        local = {p["name"]: p for p in _snap_update_result("/v2/snaps", deadline)
                 if p["name"] in wanted}
    except ValueError as exc:
        return [], ["Snap 更新检查未完成。" + str(exc)]
    rows, notes = [], []
    for candidate in offered:
        name = candidate["name"]
        item = wanted[name]
        installed = local.get(name, {})
        revision = str(candidate.get("revision", ""))
        version = candidate.get("version")
        if (not re.fullmatch(r"[1-9][0-9]*", revision) or not isinstance(version, str)
                or not version.strip() or not version.isprintable()):
            notes.append(f"{name} 的候选版本或修订号无效，已跳过。")
            continue
        size = candidate.get("download-size")
        old = str(installed.get("revision", ""))
        if revision == old:
            continue
        blocked = item.restriction
        if item.origin != "user" or not item.apps:
            blocked = "仅更新识别为用户安装的 Snap 桌面应用。"
        elif (installed.get("type") != "app" or candidate.get("type") != "app"
              or installed.get("status") != "active" or installed.get("devmode")
              or installed.get("ignore-validation") or candidate.get("ignore-validation")
              or not installed.get("tracking-channel")
              or not installed.get("id") or installed["id"] != candidate.get("id")):
            blocked = "无法核对商店身份、跟踪频道或验证状态，或应用未启用。"
        elif installed.get("hold") or installed.get("gating-hold"):
            blocked = "该应用已暂停更新。"
        elif installed.get("refresh-inhibit"):
            blocked = "应用可能仍在运行，请关闭后重新检查。"
        elif not blocked:
            try:
                if (not re.fullmatch(r"[1-9][0-9]*", old) or not item.version
                        or installed.get("version") != item.version or old != snap_revision(item)):
                    blocked = "当前版本或修订号已变化，请刷新软件清单。"
            except (OSError, ValueError, RuntimeError) as exc:
                blocked = "无法核对当前 Snap 修订号。" + str(exc)
        rows.append(Upgrade(item, version, download=size if type(size) is int and size > 0 else None,
                            revision=revision, installed_revision=old, blocked=blocked))
    return rows, notes


def snap_update_preview(rows):
    rows = list(rows)
    if not rows:
        return ""
    for row in rows:
        item = row.item
        if (row.blocked or item.source != "snap" or item.origin != "user" or item.restriction
                or not item.apps or not SNAP_NAME.fullmatch(item.name)
                or not re.fullmatch(r"[1-9][0-9]*", row.revision or "")):
            raise ValueError(f"{item.name} 不可更新。{row.blocked or item.restriction}")
    fresh, notes = snap_updates([row.item for row in rows])
    if notes:
        raise ValueError("\n".join(notes))
    lookup = {row.item.name: row for row in fresh}
    lines = ["Snap · 按当前跟踪的频道检查，逐项授权更新到所列修订版。",
             "snapd 会迁移应用配置，并按系统策略保留回退版本。下载量为整包估算。"]
    for row in rows:
        item = row.item
        now = lookup.pop(item.name, None)
        if now and now.blocked:
            raise ValueError(f"{item.name} 已停止更新。{now.blocked}")
        if (not now or (now.installed_revision, now.version, now.revision, now.download)
                != (row.installed_revision, row.version, row.revision, row.download)):
            raise ValueError(f"{item.name} 的 Snap 更新信息已变化，请重新检查。")
        lines.append(f"  {item.name}   {item.version} (#{row.installed_revision}) → "
                     f"{row.version} (#{row.revision})   {human_size(row.download)}")
    return "\n".join(lines)


def run_snap_update(row, emit):
    """Pin only this request. Keep the existing tracking channel and revision retention."""
    try:
        require_authorization_support()
        snap_update_preview([row])
        name = row.item.name
        emit(f"正在请求系统授权，更新 {name} 至修订号 {row.revision}…\n")
        with subprocess.Popen([POLKIT, SNAP, "refresh", name, "--revision=" + row.revision],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              encoding="utf-8", errors="replace", bufsize=1) as process:
            for line in process.stdout:
                emit(line)
            code = process.wait()
        if code:
            raise RuntimeError(f"{name} 更新未完成。{authorization_failure(code)}")
        current = snap_item(name)
        if current.version != row.version or snap_revision(current) != row.revision:
            raise RuntimeError(f"{name} 操作后无法核对新版本，请刷新应用清单。")
        emit(f"{name} 已更新到 {row.version}（修订号 {row.revision}）。\n")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(str(exc)) from exc


def _image_tool():
    for directory in ("/usr/bin", "/usr/local/bin"):
        path = Path(directory) / "appimageupdatetool"
        try:
            if (os.geteuid() and path.is_file() and os.access(path, os.X_OK)
                    and path.resolve(strict=True) == path and all(
                        p.stat().st_uid == 0 and not p.stat().st_mode & 0o6022
                        for p in (path, *path.parents))):
                return str(path)
        except (OSError, RuntimeError):
            pass
    return ""


def _image_info(path):
    """Inspect Type 2 ELF64 metadata directly. Never run an AppImage for inspection."""
    import struct
    st = path.lstat()
    if (not _private_parent(path) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
            or st.st_uid != os.getuid() or st.st_mode & 0o6022 or not os.access(path, os.X_OK)
            or not os.access(path.parent, os.W_OK) or path.parent.stat().st_mode & 0o002):
        raise ValueError("文件归属、权限或目录不符合更新要求。")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        def read(offset, length):
            if offset + length > st.st_size or length > 1024 * 1024:
                raise ValueError("无效的 AppImage 文件。")
            stream.seek(offset)
            data = stream.read(length)
            if len(data) != length:
                raise ValueError("AppImage 正在变化。")
            return data

        head = read(0, 64)
        start = struct.unpack_from("<Q", head, 40)[0]
        size, count, names = struct.unpack_from("<HHH", head, 58)
        if (head[:6] != b"\x7fELF\x02\x01" or head[8:11] != b"AI\x02"
                or size != 64 or not names < count <= 4096):
            raise ValueError("仅支持带更新记录的 64 位 Type 2 AppImage。")
        sections = list(struct.iter_unpack("<I20xQQ24x", read(start, size * count)))
        table = read(*sections[names][1:])
        records = [(offset, length) for index, offset, length in sections
                   if table.startswith(b".upd_info\0", index)]
        if len(records) != 1:
            raise ValueError("缺少唯一的内嵌更新记录。")
        source = read(*records[0]).rstrip(b"\0").decode("ascii")
        if (not re.fullmatch(r"gh-releases-zsync\|[A-Za-z0-9-]+\|[A-Za-z0-9_.-]+\|"
                             r"[A-Za-z0-9_.-]+\|[A-Za-z0-9_.*+-]+\.zsync", source)
                or ".." in source or re.search("codex|chatgpt", source, re.I)):
            raise ValueError("未找到可用的 GitHub Releases 更新源。")
        digest = hashlib.sha256()
        stream.seek(0)
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return source, digest.hexdigest(), (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_size)


def _image_operation(item, expected=None, emit=None):
    path, tool = Path(item.location), _image_tool()
    if (not tool or item.protected_app or item.source != "local" or item.origin != "user"
            or item.state != "AppImage" or path.name != item.name or not path.name.lower().endswith(".appimage")):
        raise ValueError("AppImage 更新组件或目标不可用。")
    source, digest, stamp = _image_info(path)
    revision = digest + "-" + "-".join(map(str, stamp))
    if expected and (expected.blocked or revision != expected.revision):
        raise ValueError(f"{item.name} 已变化，请重新检查。")
    with tempfile.TemporaryDirectory(prefix=".appimage-update-", dir=str(path.parent)) as folder:
        env = dict(PATH="/usr/bin:/bin", LC_ALL="C", HOME=folder, TMPDIR=folder)

        def invoke(option, target):
            return subprocess.run([tool, option, str(target)], cwd=folder, env=env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=25 if option == "-j" else 1200).returncode

        code = invoke("-j", path)
        if not expected and code == 0:
            return None
        if code != 1:
            raise ValueError("没有可确认的更新，请重新检查。")
        if emit is None:
            return (f"  {item.name}  ·  GitHub  {'/'.join(source.split('|')[1:3])}"
                    if expected else Upgrade(item, version="有可用更新", revision=revision, blocked=""))
        emit(f"正在更新 {item.name} 的临时副本…\n")
        copy = Path(folder) / "update.AppImage"
        shutil.copy(path, copy)
        if _image_info(copy)[:2] != (source, digest) or invoke("-O", copy) != 0:
            raise ValueError("副本更新未完成，已保留原文件。")
        new_source, new_digest, _ = _image_info(copy)
        if (new_source != source or digest == new_digest or invoke("-j", copy) != 0
                or _image_info(path) != (source, digest, stamp)):
            raise ValueError("更新结果或原文件状态无法核对，未替换。")
        copy.chmod(path.stat().st_mode & 0o777)
        os.replace(copy, path)


def image_updates(items):
    targets = [i for i in items if i.source == "local" and i.state == "AppImage"
               and i.origin == "user" and not i.protected_app]
    if targets and not _image_tool():
        return [], ["检测到独立 AppImage，缺少由系统管理的 appimageupdatetool，已跳过。"]
    rows, notes = [], []
    for item in targets:
        try:
            row = _image_operation(item)
            if row:
                rows.append(row)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            notes.append(f"{item.name} 无法确认 GitHub Releases 更新源或检查失败，已跳过。")
    return rows, notes


def image_update_preview(rows):
    try:
        lines = [_image_operation(row.item, row) for row in rows]
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise ValueError("无法重新核对 AppImage，请稍后重试。") from exc
    return ("AppImage · 将替换原文件，不保留旧版。请确认信任下列仓库。"
            "具体版本和下载大小未知，按执行时的发布内容更新。\n" + "\n".join(lines)) if lines else ""


def run_image_update(row, emit):
    try:
        _image_operation(row.item, row, emit)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"{row.item.name} 更新未完成，请核对文件。") from exc
    emit(f"{row.item.name} 已更新。\n")


def _apt_name(p):
    return p.name.partition(":")[0] + (":" + p.arch if p.arch != "all" else "")


def independent_plan(rows, current, pending):
    """Existing unconfigured packages must not be passed to dpkg, even indirectly."""
    import apt_pkg
    if any(current[name].state != "unpacked" for name in pending):
        raise ValueError("系统存在未完成的配置或触发器，不能独立更新。")
    if not hasattr(os, "memfd_create") or not Path("/proc/self/fd").is_dir():
        raise ValueError("此系统缺少独立更新需要的只读文件支持。")
    with _update_cache() as cache:
        pending_keys = {cache[_apt_name(current[name])].fullname for name in pending}
        blocked = {name for name in pending_keys if cache[name].is_inst_broken}
        if cache.broken_count != len(blocked):
            raise ValueError("另有已安装的软件存在依赖异常，已停止。")
        selected = set()
        for row in rows:
            base = row.item.name.partition(":")[0]
            if sum(p.name.partition(":")[0] == base for p in current.values()) != 1:
                raise ValueError(f"{base} 有多个安装架构，不能独立更新。")
            pkg = cache[_apt_name(row.item)]
            new = pkg.candidate
            if (not new or new.version != row.version or new.sha256 != row.digest
                    or not new.origins or not new.origins[0].trusted
                    or not (new.uri or "").startswith(("https://", "http://"))
                    or not row.download or apt_pkg.version_compare(new.version, row.item.version) <= 0):
                raise ValueError(f"无法验证 {row.item.name} 的候选包。")
            for dep in new.get_dependencies("Depends", "PreDepends"):
                if not any(v.package.fullname not in pending_keys for v in dep.installed_target_versions):
                    raise ValueError(f"{pkg.name} 需要先满足依赖 {dep.rawstr}，已停止独立更新。")
            for dep in new.get_dependencies("Conflicts", "Breaks", "Replaces"):
                if any(v.package.fullname != pkg.fullname for v in dep.installed_target_versions):
                    raise ValueError(f"{pkg.name} 可能替换或影响其他包，已停止。\n" + dep.rawstr)
            selected.add(pkg.fullname)
            pkg.mark_install(auto_fix=False, auto_inst=False, from_user=False)
        changes = cache.get_changes()
        if ({p.fullname for p in changes} != selected or any(not p.marked_upgrade for p in changes)
                or cache.broken_count != len(blocked)
                or any(not cache[name].is_inst_broken for name in blocked)):
            raise ValueError("所选更新可能改变其他软件或依赖状态，请改为逐项预览。")
    return ("独立更新 · 系统中有未配置的包（" + "、".join(sorted(pending)) + "）。\n"
            "已核对现有依赖，只下载并安装上面选定的可信 DEB 包。原有依赖问题会保留。\n"
            "确认后先校验下载文件并让 dpkg 模拟安装，检查通过后才请求系统授权。")


def _checked_command(args, emit, progress):
    """Stream APT/dpkg output. Neither auto-repair dependencies nor run a global cache clean."""
    require_authorization_support()
    emit("正在请求系统授权…\n")
    with subprocess.Popen([POLKIT, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", bufsize=1) as proc:
        for line in proc.stdout:
            fields = line.rstrip().split(":", 3)
            if len(fields) == 4 and fields[0] in ("dlstatus", "pmstatus"):
                try:
                    percent = min(100., max(0., float(fields[2].replace(",", "."))))
                    progress(("下载" if fields[0] == "dlstatus" else "安装") + f"进度  {percent:.0f}%", percent)
                    continue
                except ValueError:
                    pass
            emit(line)
        code = proc.wait()
    if code:
        raise RuntimeError(authorization_failure(code))


def _sealed_deb(path, row):
    """Pin verified bytes across the authorization dialog, with no replaceable pathname."""
    import fcntl
    fd = os.memfd_create("apt-update.deb", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        sha = hashlib.sha256()
        with path.open("rb") as src, os.fdopen(fd, "wb", closefd=False) as dest:
            for part in iter(lambda: src.read(1024 * 1024), b""):
                sha.update(part)
                dest.write(part)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW |
                    fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        if sha.hexdigest() != row.digest or os.fstat(fd).st_size != row.download:
            raise ValueError(f"{row.item.name} 的下载文件校验失败。")
        os.lseek(fd, 0, os.SEEK_SET)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _run_independent(rows, emit, progress):
    import apt
    import apt.progress.base
    total, finished = sum(r.download for r in rows), 0

    class Meter(apt.progress.base.AcquireProgress):
        def pulse(self, owner):
            percent = min(100., 100. * (finished + self.current_bytes) / total)
            progress(f"正在下载 {row.item.title}  ·  {percent:.0f}%", percent)
            return True

    try:
        available = int(re.search(r"^MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)[1]) * 1024
    except (OSError, TypeError, ValueError):
        available = 0
    if available < total * 2 + 256 * 1024 ** 2:
        raise RuntimeError("可用内存不足以保存本次临时安装包，请减少所选数量。")
    paths = []
    with ExitStack() as files:
        with _update_cache() as cache:
            for row in rows:
                p = row.item
                v = cache[_apt_name(p)].candidate
                if not v or v.version != row.version or v.sha256 != row.digest:
                    raise RuntimeError(f"{p.name} 的候选版本已变化。")
                emit(f"正在下载并校验 {p.name}  ·  {human_size(row.download)}\n")
                with tempfile.TemporaryDirectory(prefix="ubuntu-upgrade-") as folder:
                    leaf = Path(v.filename).name
                    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9%:~+_.-]*\.deb", leaf):
                        raise ValueError("软件源中的文件名无效。")
                    fetched = Path(v.fetch_binary(folder, progress=Meter(), allow_unauthenticated=False))
                    if fetched != Path(folder) / leaf or fetched.is_symlink():
                        raise ValueError("无法核对下载路径。")
                    fd = _sealed_deb(fetched, row)
                    files.callback(os.close, fd)
                address = f"/proc/{os.getpid()}/fd/{fd}"
                for field, expected in (("Package", p.name.partition(":")[0]), ("Architecture", p.arch),
                                        ("Version", row.version)):
                    if read_command(["/usr/bin/dpkg-deb", "-f", address, field]).strip() != expected:
                        raise ValueError(f"{p.name} 文件信息与计划不一致。")
                paths.append(address)
                finished += row.download
                emit(f"{p.name} 校验通过。\n")
        progress("复查软件状态和依赖…", None)
        deb_update_preview(rows, separate=True)
        flags = ["--force-confold", "--refuse-downgrade", "--selected-only", "--skip-same-version",
                 "--abort-after=1", "--install", *paths]
        result = _simulate(["/usr/bin/dpkg", "--no-act", *flags])
        emit(result.stdout + "\n")
        if result.returncode or re.search(r"^(?:Removing|Purging|De-configuring)\s", result.stdout, re.M):
            raise RuntimeError("dpkg 模拟未通过，已停止安装。")
        progress("正在安装已核验的 DEB 包…", None)
        _checked_command(["/usr/bin/dpkg", *flags], emit, progress)
    emit("本次临时安装包已释放。\n")


def _index_date():
    stamp = Path("/var/lib/apt/periodic/update-success-stamp")
    try:
        when = time.localtime(stamp.stat().st_mtime)
        return time.strftime("%Y-%m-%d %H:%M", when)
    except OSError:
        return "时间未知"


def find_upgrades(items, online=False, refresh_index=False, emit=None):
    """An offline read never contacts the store or writes system package indexes."""
    rows, notes, unavailable = [], [], []
    if refresh_index:
        try:
            _checked_command([APT, "-o", "Acquire::Retries=1", "-o", "Acquire::http::Timeout=20",
                              "-o", "Acquire::https::Timeout=20", "-o", "APT::Update::Error-Mode=any",
                              "update"], emit, lambda *_: None)
        except (OSError, RuntimeError) as exc:
            notes.append("APT 索引未完全刷新，以下可能是旧记录。" + str(exc))
    candidates = [p for p in items if p.origin in ("user", "unknown") and not p.protected_app
                  and (p.origin == "user" or p.manual is True)]
    for fetch in ([deb_updates, snap_updates, image_updates] if online else [deb_updates]):
        try:
            found, warnings = (fetch(candidates, unavailable) if fetch is deb_updates else fetch(candidates))
            rows.extend(found)
            notes.extend(warnings)
        except Exception as exc:
            notes.append("未能检查部分来源。" + str(exc))
    rows.sort(key=lambda r: (bool(r.blocked), r.item.origin != "user",
                            r.item.source != "deb", r.item.title.casefold()))
    return rows, list(dict.fromkeys(notes)), _index_date(), sorted(unavailable, key=str.casefold)


@dataclass
class UpgradePlan:
    rows: list
    separate: bool
    log: str


def plan_upgrades(rows, include_unknown, separate):
    if not rows or len({r.item.key for r in rows}) != len(rows):
        raise ValueError("更新清单为空或有重复条目。")
    deb, snap, image = [], [], []
    groups = {"deb": deb, "snap": snap, "local": image}
    lines = [f"更新 {len(rows)} 项    ·    预计下载 {_download_size(rows)}", ""]
    for row in rows:
        p = row.item
        if (row.blocked or p.protected_app or p.issue or p.locked or p.source not in groups or
                (p.origin != "user" and not (include_unknown and p.origin == "unknown"
                                             and p.source == "deb" and p.manual is True))):
            raise ValueError(f"{p.name} 当前不可更新。{row.blocked or p.restriction}")
        groups[p.source].append(row)
        lines.append(f"{p.title}  ·  {p.name}  ·  {ORIGINS[p.origin]}\n"
                     f"    {p.version or '本地版本'}  →  {row.version}    {human_size(row.download)}")
    if deb:
        lines += ["", deb_update_preview(deb, separate)]
    if snap:
        lines += ["", snap_update_preview(snap)]
    if image:
        lines += ["", image_update_preview(image)]
    return UpgradePlan(list(rows), bool(separate and deb), "\n".join(lines))


def execute_upgrades(plan, include_unknown, emit, progress):
    completed = []
    try:
        if any(r.item.source in ("deb", "snap") for r in plan.rows):
            require_authorization_support()
        progress("复核已确认的更新计划…", None)
        fresh = plan_upgrades(plan.rows, include_unknown, plan.separate)
        if fresh != plan:
            raise RuntimeError("计划已变化，未执行更新。请重新检查。")
        debs = [r for r in plan.rows if r.item.source == "deb"]
        if debs:
            emit("\nDEB  ·  " + "、".join(r.item.name for r in debs) + "\n")
            if plan.separate:
                _run_independent(debs, emit, progress)
            else:
                progress("正在更新 DEB 软件…", None)
                _checked_command(deb_upgrade_command(debs), emit, progress)
            current = read_debs([])
            for row in debs:
                now = current.get(row.item.name)
                if not now or now.version != row.version or now.issue:
                    raise RuntimeError(f"{row.item.name} 的安装结果未能确认，请刷新后查看。")
                completed.append(row)
                emit(f"{now.name} 已更新至 {now.version}。\n")
        for row in plan.rows:
            if row.item.source == "deb":
                continue
            progress(f"正在更新 {row.item.title}…", None)
            if row.item.source == "snap":
                run_snap_update(row, emit)
            else:
                run_image_update(row, emit)
            completed.append(row)
        return True, f"已完成 {len(completed)} 项更新。"
    except Exception as exc:
        emit("\n" + str(exc) + "\n")
        return False, f"已确认完成 {len(completed)}/{len(plan.rows)} 项。其余操作已停止，请核对日志和实际版本。"


class UpdateDialog:
    def __init__(self, app):
        self.app = app
        self.rows, self.notes, self.chosen = [], [], {}
        self.closed = self.running = self.active = self.syncing = False
        self.pending = [p.name for p in app.items if p.issue]
        self.checks = []
        self.index_log = ""
        self.unavailable = []
        self.dialog, content = app._dialog("软件更新")
        self.dialog.set_default_size(894, 633)
        self.dialog.connect("delete-event", self._delete)
        self.dialog.connect("response", lambda *_: self.close())
        self.dialog.connect("destroy", self._destroyed)
        top = add(content, box(gap=12))
        add(top, styled(symbol("software-update-available-symbolic", 25), "update-logo"))
        group = add(top, box(True, 4), True)
        self.heading = add(group, label("软件更新", "heading", clip=True))
        self.subtitle = add(group, label("正在读取本机索引…", "hint", clip=True))
        self.details = add(top, button("dialog-information-symbolic", "检查详情", self._details, "flatbox",
                                       tip="查看未提供可下载版本的软件和软件源提示"))
        self.online = add(top, button("view-refresh-symbolic", "联网检查", self._online, "flatbox",
                                      tip="刷新 APT 索引，查询 Snap 商店和受支持的 AppImage"))
        self.scope = add(content, box(gap=12))
        self.only_user = add(self.scope, Gtk.CheckButton(label="仅用户安装"))
        self.only_user.set_tooltip_text("取消勾选后还可查看来源待确认、标记为手动安装的 DEB 包。")
        self.only_user.set_active(True)
        self.only_user.connect("toggled", self._filter)
        add(self.scope, box(), True)
        add(self.scope, label("保留已有配置", "ok")).set_tooltip_text(
            "保留已修改的 DEB 配置，不清空用户数据。新版本可能自行迁移设置。")
        add(self.scope, label("清理本次 DEB 下载包", "ok")).set_tooltip_text(
            "常规 APT 更新成功后清理新下载的包。Snap 的回退版本由系统管理。")
        self.banner = add(content, label("", "notice", "small", wrap=True))
        self.banner.set_max_width_chars(88)
        self.stack = add(content, Gtk.Stack(), True)
        self.stack.set_homogeneous(False)
        view = box(True, 6)
        self.stack.add_named(view, "list")
        cap = add(view, inset(box(gap=12), 10))
        self.all_check = add(cap, Gtk.CheckButton(label="全选"))
        self.all_check.connect("toggled", self._all)
        add(cap, label("软件", "subhead"), True)
        for text, width, align in (("当前版本", 142, 0), ("可用版本", 146, 0), ("预计下载", 99, 1)):
            node = add(cap, label(text, "subhead", align=align))
            node.set_size_request(width, -1)
        add(view, line())
        self.table = box(True)
        self.scroller = add(view, scroll(self.table), True)
        empty = box(True, 12)
        empty.set_valign(Gtk.Align.CENTER)
        add(empty, styled(symbol("software-update-available-symbolic", 36), "empty"))
        self.empty_title = add(empty, label("", "brand", align=.5))
        self.empty_note = add(empty, label("", "hint", align=.5, wrap=True))
        self.empty_note.set_max_width_chars(64)
        self.stack.add_named(empty, "empty")
        working = box(True, 12)
        self.stack.add_named(working, "working")
        self.stage = add(working, label("", "brand", clip=True))
        self.meter = add(working, Gtk.ProgressBar())
        self.output = app._text(working, "")
        self.output.set_monospace(False)
        self.buffer = self.output.get_buffer()
        self.log_copy = add(working, button("edit-copy-symbolic", "复制日志", self._copy_log, "flatbox"))
        self.log_copy.set_halign(Gtk.Align.START)
        add(content, line())
        bottom = add(content, box(gap=9))
        self.total = add(bottom, label("", "em", clip=True), True)
        self.cancel = add(bottom, button("", "关闭", self.close, "flatbox"))
        self.preview_button = add(bottom, button("", "预览所选", self._preview, "flatbox"))
        self.run_all = add(bottom, button("go-up-symbolic", "全部更新", self._all_preview, "primary",
                                          tip="选择列表内所有可更新的软件，先预览，再确认"))
        self.dialog.show_all()
        self._check()

    def _destroyed(self, *_):
        self.closed = True

    def _delete(self, *_):
        self.close()
        return True

    def close(self):
        if not self.active and not self.closed:
            self.dialog.destroy()

    def _report(self, title, message):
        dialog, info = self.app._dialog(title)
        dialog.set_transient_for(self.dialog)
        dialog.set_default_size(690, 450)
        add(info, label(title, "brand"))
        self.app._text(info, message)
        self.app._copy_button(info, message)
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def _details(self):
        sections = [authorization_problem(), "\n".join(self.notes), "可检查已配置可信更新源的 DEB 软件、Snap 桌面应用和部分独立 AppImage。"
                    "仅在点击联网检查后查询 Snap 和 AppImage。预装包、自动依赖、Codex 和 ChatGPT 不参与更新。",
                    "保留已修改的 DEB 配置。更新器不会清除用户数据，应用可能在升级后自行迁移设置。\n"
                    "常规 APT 更新成功后清理新下载的安装包。Snap 会按系统策略保留回退版本。",
                    (f"本机索引未提供以下 {len(self.unavailable)} 项可下载的 DEB 版本。"
                     "在支持系统授权的窗口刷新索引，仍未列出时可使用应用内更新或原安装渠道。\n"
                     + "\n".join(self.unavailable)) if self.unavailable else "",
                    self.index_log]
        self._report("检查详情", "\n\n".join(filter(None, sections)))

    def _copy_log(self):
        self.app._copy(self.buffer.get_text(self.buffer.get_start_iter(), self.buffer.get_end_iter(), True))

    def _busy(self, text, active=False):
        self.running = True
        self.active = self.app.executing = active
        self.dialog.set_deletable(not active)
        self.cancel.set_sensitive(not active)
        self.details.set_sensitive(False)
        self.online.set_sensitive(False)
        for node in (self.scope, self.banner, self.run_all, self.preview_button, self.log_copy):
            node.hide()
        self.stack.set_visible_child_name("working")
        self.total.set_text("")
        self.buffer.set_text("")
        self.stage.set_text(text)
        self.subtitle.set_text(text)
        self.heading.set_text("软件更新")
        self.fraction = None
        self.meter.set_fraction(0)
        if not getattr(self, "timer", 0):
            self.timer = GLib.timeout_add(110, self._pulse)

    def _pulse(self):
        if self.closed or not self.running:
            self.timer = 0
            return False
        if self.fraction is None:
            self.meter.pulse()
        return True

    def _progress(self, title, percent):
        def write():
            if self.closed or not self.running:
                return False
            self.stage.set_text(title)
            self.fraction = percent
            if percent is not None:
                self.meter.set_fraction(percent / 100.)
            return False
        GLib.idle_add(write)

    def _emit(self, text):
        def write():
            if not self.closed and self.running:
                self.buffer.insert(self.buffer.get_end_iter(), text)
                self.output.scroll_to_iter(self.buffer.get_end_iter(), 0., False, 0, 0)
            return False
        GLib.idle_add(write)

    def _idle(self):
        self.running = self.active = self.app.executing = False
        self.dialog.set_deletable(True)
        self.cancel.set_sensitive(True)
        self.online.set_sensitive(True)
        self.details.set_sensitive(True)

    def _check(self, online=False, refresh=False):
        self._busy("正在刷新软件源索引…" if refresh else
                   "正在检查可用版本…" if online else "正在读取本机 APT 索引…", active=refresh)
        self.from_store = online
        self.index_log = ""
        self.chosen.clear()

        def task():
            items, notes = catalog() if online else (self.app.items, [])
            rows, warnings, date, unavailable = find_upgrades(items, online, refresh, self._emit)
            return rows, notes + warnings, date, [p.name for p in items if p.issue], unavailable

        def show(result):
            if self.closed:
                return
            self.rows, self.notes, self.date, self.pending, self.unavailable = result
            if refresh:
                self.index_log = self.buffer.get_text(self.buffer.get_start_iter(), self.buffer.get_end_iter(), True)
                if any(re.match(r"^[EW]:", s) for s in self.index_log.splitlines()):
                    self.notes.insert(0, "部分软件源报告了警告或错误，请核对日志。")
            self._idle()
            self._filter()

        def fail(err):
            if not self.closed:
                show(([], ["检查失败。" + err], _index_date(), self.pending, []))
        background(task, show, fail)

    def _online(self):
        if self.running:
            return
        dialog, area = self.app._dialog("联网检查更新")
        dialog.set_transient_for(self.dialog)
        dialog.set_default_size(525, 216)
        add(area, label("查询可用版本", "brand"))
        text = add(area, label("将查询 Snap 商店和支持更新的 AppImage。刷新 APT 索引需要系统授权，"
                               "只下载软件源信息，不安装软件。", "secondary", wrap=True))
        text.set_max_width_chars(44)
        apt_refresh = add(area, Gtk.CheckButton(label="同时刷新 APT 软件源索引"))
        problem = authorization_problem()
        apt_refresh.set_active(not problem)
        apt_refresh.set_sensitive(not problem)
        if problem:
            notice = add(area, label(problem, "notice", "small", wrap=True))
            notice.set_max_width_chars(46)
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        styled(dialog.add_button("开始检查", Gtk.ResponseType.OK), "primary")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.show_all()
        ok = dialog.run() == Gtk.ResponseType.OK
        refresh = apt_refresh.get_active()
        dialog.destroy()
        if ok:
            self._check(True, refresh)

    def _filter(self, *_):
        if self.running or self.closed:
            return
        self.scope.show()
        self.run_all.show()
        self.preview_button.show()
        self.visible = [row for row in self.rows if row.item.origin == "user" or not self.only_user.get_active()]
        self.chosen = {r.item.key: r for r in self.visible if r.item.key in self.chosen and not r.blocked}
        self.checks = []
        for child in self.table.get_children():
            child.destroy()
        for row in self.visible:
            self._row(row)
        self.table.show_all()
        self.scroller.get_vadjustment().set_value(0)
        self.heading.set_text("软件更新")
        date = "APT 索引  " + self.date
        problem = authorization_problem()
        source = "已请求联网检查" if self.from_store else (
            "当前使用本机记录" if problem else "本机记录，联网可检查最新版本")
        self.subtitle.set_text(date + "   ·   " + source)
        self.subtitle.set_tooltip_text(self.subtitle.get_text())
        notices = [problem] if problem else []
        if self.pending:
            names = "、".join(self.pending[:2]) + (" 等" if len(self.pending) > 2 else "")
            notices.append(f"{names} 未完成安装。预览时将单独核对所选 DEB 的依赖，不处理未选软件。")
        if self.notes and (not self.pending or len(self.notes) > 1 or not self.notes[0].startswith("APT 发现")):
            notices.append("部分来源需要核对，请查看检查详情。")
        self.banner.set_text(" ".join(notices))
        self.banner.set_visible(bool(notices))
        self.stack.set_visible_child_name("list" if self.visible else "empty")
        self.empty_title.set_text("当前范围内未找到可用更新")
        self.empty_note.set_text("可点击「联网检查」刷新软件源并查询 Snap 和 AppImage。没有可用更新源的独立软件需要通过原渠道检查。"
                                 if not self.from_store and not problem else "可查看「检查详情」了解来源限制或检查中遇到的问题。")
        self._summary()

    def _row(self, row):
        item = row.item
        outer = add(self.table, styled(box(True, 4), "upgrade-row"))
        body = add(outer, box(gap=12))
        ck = add(body, Gtk.CheckButton())
        ck.get_accessible().set_name("更新 " + item.title)
        ck.set_sensitive(not row.blocked)
        ck.set_active(item.key in self.chosen)
        ck.connect("toggled", self._choose, row)
        self.checks.append((ck, row))
        picture(add(body, Gtk.Image()), item.icon, 36, self.app.scale)
        names = add(body, box(True, 3), True)
        add(names, label(item.title, "rowtitle", clip=True))
        source = "AppImage" if item.source == "local" else SOURCES[item.source]
        desc = source + "  ·  " + (item.name if item.origin == "user" else "来源待确认  ·  " + item.name)
        add(names, label(desc, "rowmeta", clip=True))
        old, new = item.version or "本地版本", row.version
        if item.source == "snap" and old == new:
            old, new = old + " #" + row.installed_revision, new + " #" + row.revision
        for value, width, kind, align in ((old, 142, "secondary", 0), (new, 146, "upgrade-version", 0),
                                          (human_size(row.download), 99, "space", 1)):
            cell = add(body, label(value, kind, align=align, clip=True))
            cell.set_size_request(width, -1)
        outer.set_tooltip_text(f"{item.title}  ·  {item.name}\n{old} → {new}\n{item.evidence}")
        if row.blocked:
            add(outer, label(row.blocked, "issue", "small", clip=True))

    def _choose(self, check, row):
        if self.syncing or self.running:
            return
        if check.get_active() and not row.blocked:
            self.chosen[row.item.key] = row
        else:
            self.chosen.pop(row.item.key, None)
        self._summary()

    def _all(self, ck):
        if self.syncing or self.running:
            return
        self.chosen = ({r.item.key: r for r in self.visible if not r.blocked} if ck.get_active() else {})
        self._summary()

    def _summary(self):
        eligible = sum(not r.blocked for r in self.visible)
        count = len(self.chosen)
        self.syncing = True
        for check, row in self.checks:
            check.set_active(row.item.key in self.chosen)
        self.all_check.set_inconsistent(0 < count < eligible)
        self.all_check.set_active(eligible == count and bool(count))
        self.all_check.set_sensitive(bool(eligible))
        self.syncing = False
        self.preview_button.set_sensitive(bool(count))
        self.run_all.set_sensitive(bool(eligible))
        total = f"已选 {count} 项" if count else f"{eligible} 项可更新"
        self.total.set_text(total + "   ·   预计下载 " + _download_size(
            list(self.chosen.values()) if count else [r for r in self.visible if not r.blocked]))

    def _all_preview(self):
        if self.running:
            return
        self.chosen = {r.item.key: r for r in self.visible if not r.blocked}
        self._summary()
        self._preview()

    def _preview(self):
        if not self.chosen or self.running:
            return
        entries = list(self.chosen.values())
        include_unknown = not self.only_user.get_active()
        separate = bool(self.pending and any(r.item.source == "deb" for r in entries))
        self._busy("正在核对版本、安装状态和依赖…")

        def failed(message):
            if self.closed:
                return
            self._idle()
            self._filter()
            self._report("无法更新所选软件", message + "\n\n本次预览没有安装软件，可调整选择后重试。")

        def confirm(plan):
            if self.closed:
                return
            self._idle()
            self._filter()
            dialog, content = self.app._dialog("更新预览")
            dialog.set_transient_for(self.dialog)
            dialog.set_default_size(746, 538)
            add(content, label(f"核对 {len(entries)} 项更新", "heading"))
            problem = authorization_problem() if any(r.item.source in ("deb", "snap") for r in entries) else ""
            msg = "请先保存工作并关闭相关应用。更新中断时，已完成的操作不会自动撤销。"
            if any(r.item.source == "deb" for r in entries):
                msg = "保留已修改的配置，不清理个人数据。更新成功后清理本次下载的 DEB 包。" + msg
            if plan.separate:
                msg = "当前有未配置的包，所选 DEB 将通过 dpkg 独立更新。" + msg
            note = add(content, label(problem or msg, "notice" if problem or plan.separate else "info", wrap=True))
            note.set_max_width_chars(67)
            self.app._text(content, plan.log)
            if problem:
                add(content, label("本次仅预览，未下载安装包。", "hint"))
                dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
                dialog.show_all()
                dialog.run()
                dialog.destroy()
                return
            agree = add(content, Gtk.CheckButton(label="我已核对版本、更新范围和安装方式"))
            dialog.add_button("取消", Gtk.ResponseType.CANCEL)
            start = styled(dialog.add_button("确认更新", Gtk.ResponseType.OK), "primary")
            start.set_sensitive(False)
            agree.connect("toggled", lambda check: start.set_sensitive(check.get_active()))
            dialog.set_default_response(Gtk.ResponseType.CANCEL)
            dialog.show_all()
            ok = dialog.run() == Gtk.ResponseType.OK and agree.get_active()
            dialog.destroy()
            if ok and not self.closed:
                self._execute(plan, include_unknown)
        background(lambda: plan_upgrades(entries, include_unknown, separate), confirm, failed)

    def _execute(self, plan, include_unknown):
        self._busy("正在复核更新计划…", active=True)

        def done(result):
            if self.closed:
                return
            success, message = result
            self._idle()
            self.stage.set_text("更新完成" if success else "更新未全部完成")
            self.subtitle.set_text(message)
            self.meter.set_fraction(1. if success else 0.)
            self.buffer.insert(self.buffer.get_end_iter(), "\n" + message + "\n")
            self.total.set_text("正在刷新主窗口。可关闭此页或再次联网检查。")
            self.log_copy.show()
            self.chosen.clear()
            self.app.refresh(message)
        background(lambda: execute_upgrades(plan, include_unknown, self._emit, self._progress),
                   done, lambda error: done((False, error)))


class Uninstaller:
    def __init__(self):
        self.items, self.visible, self.notes = [], [], []
        self.deb_index = {}
        self.group, self.page, self.sort_index = "apps", 0, 0
        self.mark_filter = ""
        self.batch = False
        self.picks = {}
        self.post_scan = []
        self.updates = None
        self.selected = None
        self.busy, self.rebuilding, self.closed = False, False, False
        self.filter_before_search = None
        self.query = ""
        self.window = Gtk.Window(title=TITLE)
        self.window.set_default_size(1240, 790)
        self.window.set_size_request(900, 570)
        self.window.set_position(Gtk.WindowPosition.CENTER)
        self.window.connect("delete-event", self._before_close)
        self.window.connect("destroy", self._close)
        self.window.connect("key-press-event", self._key)
        self.scale = self.window.get_scale_factor()
        self.window.set_icon(mark(64, self.scale))
        self.theme = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), self.theme,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        settings = Gtk.Settings.get_default()
        self.dark = (settings.get_property("gtk-application-prefer-dark-theme") or
                     "dark" in settings.get_property("gtk-theme-name").lower())
        self._header()
        self._apply_theme()
        frame = box(True)
        self.window.add(frame)
        problem = authorization_problem()
        if problem:
            warning = add(frame, label(problem, "notice", "small", wrap=True))
            warning.set_max_width_chars(85)
        content = add(frame, box(), True)
        self._sidebar(content)
        self._center(content)
        self._inspector(content)
        self.window.show_all()
        self.batch_panel.hide()
        self.batchbar.hide()
        self.select_page.hide()
        self.search.grab_focus()
        self._detail(None)
        self.refresh()

    def _header(self):
        bar = Gtk.HeaderBar(title=TITLE, show_close_button=True)
        self.window.set_titlebar(bar)
        brand = box(gap=10)
        logo = Gtk.Image.new_from_surface(Gdk.cairo_surface_create_from_pixbuf(
            mark(34, self.scale), self.scale, None))
        add(brand, logo)
        add(brand, label("软件卸载器", "brand"))
        bar.pack_start(brand)
        self.search = styled(Gtk.SearchEntry(), "search")
        self.search.set_width_chars(32)
        self.search.set_max_width_chars(44)
        self.search.set_placeholder_text("搜索应用、包名或简介  ·  Ctrl+F")
        self.search.set_tooltip_text("跨分类搜索，支持多个关键词")
        self.search.connect("search-changed", self._search)
        self.search.connect("activate", self._focus_list)
        bar.set_custom_title(self.search)
        self.theme_button = button("weather-clear-night-symbolic", "", self._toggle, "icon", tip="切换深浅色")
        self.theme_image = self.theme_button.get_child().get_children()[0]
        bar.pack_end(self.theme_button)
        self.refresh_button = button("view-refresh-symbolic", "", self.refresh, "icon", tip="刷新软件清单  F5")
        bar.pack_end(self.refresh_button)

    def _toggle(self):
        self.dark = not self.dark
        self._apply_theme()

    def _apply_theme(self):
        css = STYLE
        for key, value in (DARK if self.dark else LIGHT).items():
            css = css.replace("@" + key, value)
        self.theme.load_from_data(css.encode("utf-8"))
        self.theme_image.set_from_icon_name(
            "weather-clear-symbolic" if self.dark else "weather-clear-night-symbolic", Gtk.IconSize.MENU)
        self.theme_button.set_tooltip_text("切换为浅色" if self.dark else "切换为深色")

    def _sidebar(self, parent):
        rail = add(parent, styled(box(True), "rail"))
        rail.set_size_request(198, -1)
        sections = box(True)
        add(rail, scroll(sections), True)
        styled(sections, "nav-area")
        self.nav = {}
        for number, (key, title, icon) in enumerate(GROUPS):
            if key in ("apps", "deb"):
                add(sections, inset(label("软件库" if number == 0 else "来源", "subhead"), 23, 18, 8))
            btn = styled(Gtk.Button(), "nav")
            btn.connect("clicked", lambda _b, k=key: self._navigate(k))
            row = box(gap=10)
            btn.add(row)
            add(row, symbol(icon))
            add(row, label(title), True)
            count = add(row, label("—", "ncount", align=1))
            self.nav[key] = btn, count
            add(sections, inset(btn, 10, 1))
            if key == "user":
                btn.set_tooltip_text("根据初装清单、安装记录和入口位置推断。请在详情查看依据。")
            if key == "local":
                btn.set_tooltip_text("独立桌面启动器和用户本地命令，仅供查看")
        add(sections, inset(line(), 20, 15, 12))
        self.update_btn = add(sections, inset(button("software-update-available-symbolic", "软件更新",
                           self._updates, "scan", tip="检查可用版本，预览并批量更新用户安装的软件"), 12, 0, 8))
        self.scan_btn = add(sections, inset(button("folder-saved-search-symbolic", "扫描卸载残留",
                           lambda: self._scan(None), "scan", tip="检查已卸载软件留下的缓存、配置和数据"), 12))
        footer = add(rail, inset(box(True, 7), 21, 14, 21))
        disk = add(footer, box(gap=7))
        add(disk, styled(symbol("drive-harddisk-symbolic", 16), "secondary"))
        add(disk, label("系统磁盘", "em", "small"), True)
        self.percent = add(disk, label("", "hint"))
        self.meter = add(footer, Gtk.ProgressBar())
        self.space_left = add(footer, label("", "hint"))
        self._disk()

    def _disk(self):
        usage = shutil.disk_usage("/")
        self.percent.set_text(f"{usage.used/usage.total:.0%}")
        self.meter.set_fraction(usage.used / usage.total)
        self.space_left.set_text("可用 " + human_size(usage.free))
        self.meter.set_tooltip_text(f"已用 {human_size(usage.used)}，共 {human_size(usage.total)}")

    def _center(self, parent):
        center = add(parent, box(True), True)
        head = add(center, inset(box(gap=8), 20, 17, 7))
        self.heading = add(head, label("全部软件", "heading"))
        self.count = add(head, label("", "hint", clip=True), True)
        self.batch_btn = add(head, button("checkbox-symbolic", "批量选择", self._toggle_batch,
                                          "flatbox", "smallcontrol", tip="选择多个软件，再统一预览"))
        self.batch_btn.set_valign(Gtk.Align.CENTER)
        menu = Gtk.Menu()
        self.sort_btn = styled(Gtk.MenuButton(), "flatbox", "smallcontrol")
        menu_content = box(gap=7)
        self.sort_btn.add(menu_content)
        add(menu_content, symbol("view-sort-descending-symbolic"))
        self.sort_text = add(menu_content, label(SORTS[0], "small"))
        add(menu_content, symbol("go-down-symbolic", 12))
        for i, title in enumerate(SORTS):
            option = Gtk.MenuItem(label=title)
            option.connect("activate", lambda _w, ix=i: self._sort(ix))
            menu.append(option)
        menu.show_all()
        self.sort_btn.set_popup(menu)
        self.sort_btn.set_valign(Gtk.Align.CENTER)
        add(head, self.sort_btn)

        captions = add(center, inset(box(gap=8), 22, 4, 7))
        self.select_page = add(captions, styled(Gtk.CheckButton(label="本页"), "small"))
        self.select_page.set_tooltip_text("选择或取消本页可批量卸载的软件")
        self.select_page.connect("toggled", self._pick_page)
        self.mark_btn = styled(Gtk.MenuButton(), "smallcontrol")
        mark_box = box(gap=6)
        self.mark_btn.add(mark_box)
        self.mark_title = add(mark_box, label("全部标记", "subhead"))
        add(mark_box, symbol("go-down-symbolic", 12))
        menu = Gtk.Menu()
        for key, title in MARKS:
            option = Gtk.MenuItem(label=title)
            option.connect("activate", lambda _w, k=key: self._mark(k))
            menu.append(option)
        menu.show_all()
        self.mark_btn.set_popup(menu)
        self.mark_btn.set_tooltip_text("按 APT 手动或自动安装标记筛选 DEB 包")
        add(captions, self.mark_btn)
        add(captions, box(), True)
        source_label = add(captions, label("来源", "subhead", align=0.5))
        source_label.set_size_request(55, -1)
        size_label = add(captions, label("占用空间", "subhead", align=1))
        size_label.set_size_request(90, -1)
        add(center, inset(line(), 22, 0, 6))
        self.stack = add(center, Gtk.Stack(), True)
        self.stack.set_homogeneous(False)
        self.rows = styled(Gtk.ListBox(), "catalog")
        self.rows.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.rows.set_activate_on_single_click(False)
        self.rows.connect("row-selected", self._selected)
        self.scroller = scroll(self.rows)
        self.stack.add_named(self.scroller, "items")
        self.loading = box(True, 14)
        self.loading.set_valign(Gtk.Align.CENTER)
        spinner = add(self.loading, Gtk.Spinner())
        spinner.set_size_request(28, 28)
        spinner.start()
        add(self.loading, label("正在读取本机软件…", "secondary", align=.5))
        self.stack.add_named(self.loading, "loading")
        placeholder = box(True, 12)
        placeholder.set_valign(Gtk.Align.CENTER)
        self.stack.add_named(placeholder, "empty")
        add(placeholder, styled(symbol("system-search-symbolic", 38), "empty"))
        self.empty_title = add(placeholder, label("没有匹配的软件", "brand", align=.5))
        self.empty_hint = add(placeholder, label("", "hint", align=.5, wrap=True))
        self.reset = add(placeholder, button("", "查看全部软件", self._reset, "linktext"))
        self.reset.set_halign(Gtk.Align.CENTER)

        self.batchbar = add(center, styled(box(), "batchbar"))
        batch_content = add(self.batchbar, inset(box(gap=8), 17, 6), True)
        self.pick_count = add(batch_content, label("", "batch-title", clip=True), True)
        add(batch_content, button("", "清空选择", self._clear_picks, "linktext", "smallcontrol"))
        add(center, line())
        bottom = add(center, inset(box(gap=5), 16, 9))
        self.problem = add(bottom, button("dialog-warning-symbolic", "", self._notes, "icon", tip="查看读取提示"))
        self.status = add(bottom, label("", "hint", clip=True), True)
        self.prev = add(bottom, button("go-previous-symbolic", "", lambda: self._move(-1), "icon", tip="上一页"))
        self.pages = add(bottom, label("", "hint", align=.5))
        self.next = add(bottom, button("go-next-symbolic", "", lambda: self._move(1), "icon", tip="下一页"))

    def _inspector(self, parent):
        aside = add(parent, styled(box(True), "details"))
        aside.set_size_request(320, -1)
        self.right = add(aside, box(True), True)
        self.batch_panel = add(aside, inset(box(True, 12), 19, 20), True)
        add(self.batch_panel, label("待卸载清单", "heading"))
        self.pick_total = add(self.batch_panel, label("", "summary-total"))
        self.pick_note = add(self.batch_panel, label("", "hint", wrap=True))
        add(self.batch_panel, line())
        self.basket = box(True)
        add(self.batch_panel, scroll(self.basket), True)
        self.batch_purge = add(self.batch_panel, Gtk.CheckButton(label="同时清除 DEB 系统配置"))
        self.batch_scan = add(self.batch_panel, button("system-search-symbolic", "查看关联文件",
                               lambda: self._scan(list(self.picks.values())), "flatbox"))
        self.batch_action = add(self.batch_panel, button("user-trash-symbolic", "预览批量卸载",
                                 self._start, "primary"))
        add(self.batch_panel, label("确认前可核对每一项和连带影响", "hint", align=.5, wrap=True))
        self.right_stack = add(self.right, Gtk.Stack(), True)
        self.right_stack.set_homogeneous(False)
        empty = inset(box(True, 14), 24)
        empty.set_valign(Gtk.Align.CENTER)
        emblem = add(empty, styled(symbol("package-x-generic-symbolic", 40), "splash"))
        emblem.set_halign(Gtk.Align.CENTER)
        add(empty, label("软件详情", "brand", align=.5))
        add(empty, label("选择左侧条目，查看版本、来源和卸载选项。", "hint", align=.5, wrap=True))
        self.right_stack.add_named(empty, "empty")
        self.details = inset(box(True), 22, 22, 12)
        self.right_stack.add_named(scroll(self.details), "info")
        self.controls = add(self.right, inset(box(True, 10), 22, 10, 20))
        self.purge = add(self.controls, Gtk.CheckButton(label="同时清除系统配置"))
        self.purge.set_tooltip_text("使用 APT purge 移除软件包管理的系统级配置")
        self.related = add(self.controls, button("folder-saved-search-symbolic", "查看关联文件",
                           lambda: self._scan([self.selected]), "flatbox", tip="只读查看当前软件关联的缓存、配置和数据"))
        self.action = add(self.controls, button("user-trash-symbolic", "预览卸载", self._start, "primary"))
        self.reveal = add(self.controls, button("folder-symbolic", "打开所在目录", self._reveal, "flatbox"))
        self.caption = add(self.controls, label("确认清单后才会请求系统授权", "hint", align=.5, wrap=True))

    def _metadata(self, title, text, copy=False):
        row = add(self.details, inset(box(gap=8), 0, 6))
        add(row, label(title, "hint"))
        value = add(row, label(text or "—", "label-value", align=1, clip=True), True)
        value.set_tooltip_text(text or "—")
        value.set_selectable(True)
        if copy:
            btn = button("edit-copy-symbolic", "", lambda: self._copy(text), "icon", tip="复制" + title)
            add(row, btn)

    def _detail(self, item):
        self.selected = item
        self.purge.set_active(False)
        for widget in self.details.get_children():
            widget.destroy()
        self.controls.set_visible(item is not None)
        self.right_stack.set_visible_child_name("info" if item else "empty")
        if not item:
            return
        icon = add(self.details, Gtk.Image())
        picture(icon, item.icon, 74, self.scale)
        title = add(self.details, inset(label(item.title, "heading", align=.5, wrap=True), 0, 10, 7))
        title.set_justify(Gtk.Justification.CENTER)
        title.set_max_width_chars(15)
        tags = add(self.details, box(gap=6))
        tags.set_halign(Gtk.Align.CENTER)
        add(tags, label(SOURCES[item.source], "chip"))
        add(tags, label(item.status, "warn" if item.issue else "ok"))
        if item.description:
            summary = add(self.details, inset(label(item.description, "secondary", align=.5, wrap=True),
                                              0, 14, 0))
            summary.set_justify(Gtk.Justification.CENTER)
            summary.set_lines(3)
            summary.set_ellipsize(Pango.EllipsizeMode.END)
            summary.set_tooltip_text(item.description)
        add(self.details, inset(line(), 0, 18, 9))
        self._metadata("软件包" if item.source != "local" else "标识", item.name, True)
        if item.source != "local":
            self._metadata("版本", item.version)
            self._metadata("安装大小" if item.source == "deb" else "当前包大小", human_size(item.size))
        if item.source == "deb":
            self._metadata("架构", item.arch)
            self._metadata("APT 标记", {True: "手动安装", False: "自动安装", None: "未知"}[item.manual])
        elif item.source == "local" and item.size is not None:
            self._metadata("文件大小", human_size(item.size))
        self._metadata("安装来源", ORIGINS[item.origin])
        if item.installed_on:
            self._metadata("安装日期", item.installed_on)
        if item.evidence:
            note = add(self.details, inset(label(item.evidence, "hint", wrap=True), 0, 5, 6))
            note.set_tooltip_text(item.evidence)
        for key, value in (("入口位置" if item.source == "local" else "挂载位置", item.location),
                           ("指向程序", item.executable)):
            if value:
                add(self.details, inset(label(key, "subhead"), 0, 10, 3))
                path = add(self.details, label(value, "secondary", "small", wrap=True))
                path.set_selectable(True)
                path.set_tooltip_text(value)
        if len(item.apps) > 1:
            add(self.details, inset(label("同一软件包包含 " + "、".join(item.apps), "info", "small",
                                          wrap=True), 0, 9))
        if item.restriction:
            add(self.details, inset(label(item.restriction, "notice" if item.issue else "info",
                                          "small", wrap=True), 0, 10))
        self.details.show_all()
        detail_area = self.right_stack.get_child_by_name("info")
        detail_area.get_vadjustment().set_value(0)
        self.controls.set_visible(not item.protected_app or item.source == "local")
        self.related.set_visible(not item.protected_app)
        self.purge.set_visible(item.source == "deb" and not item.restriction)
        self.action.set_visible(not item.restriction)
        self.reveal.set_visible(item.source == "local")
        self.caption.set_visible(not item.restriction)
        self.caption.set_text("确认清单后才会请求系统授权" if item.source == "deb" else "检查 Snap 应用和修订号后再确认")
        self.controls.set_sensitive(not self.busy)

    def _copy(self, text):
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1)
        self._status("已复制到剪贴板")

    def _reveal(self):
        if self.selected and self.selected.source == "local":
            try:
                Gtk.show_uri_on_window(self.window, Path(self.selected.location).parent.as_uri(),
                                       Gtk.get_current_event_time())
            except (GLib.Error, ValueError) as exc:
                self._report("无法打开目录", str(exc))

    def _status(self, text):
        self.status.set_text(text)
        self.status.set_tooltip_text(text)

    def _mark(self, key):
        self.mark_filter, self.page = key, 0
        if key and self.group in ("snap", "local"):
            self.group = "deb"
        self._render()

    def _toggle_batch(self):
        if self.busy:
            return
        self.batch = not self.batch
        self.picks.clear()
        self.batch_purge.set_active(False)
        self.right.set_visible(not self.batch)
        for widget in (self.batch_panel, self.batchbar, self.select_page):
            widget.set_visible(self.batch)
        ctx = self.batch_btn.get_style_context()
        (ctx.add_class if self.batch else ctx.remove_class)("batchmode")
        self.batch_btn.get_child().get_children()[-1].set_text("退出批量" if self.batch else "批量选择")
        self.batch_btn.set_tooltip_text("退出并清空选择" if self.batch else "选择多个软件，再统一预览")
        self._render(keep=True)

    def _pick_one(self, ck, item):
        if self.rebuilding or not self.batch or self.busy:
            return
        if ck.get_active() and not item.batch_restriction:
            self.picks[item.key] = item
        else:
            self.picks.pop(item.key, None)
        self._update_basket()

    def _pick_page(self, ck):
        if self.rebuilding or not self.batch or self.busy:
            return
        for row in self.rows.get_children():
            if not row.item.batch_restriction:
                if ck.get_active():
                    self.picks[row.item.key] = row.item
                else:
                    self.picks.pop(row.item.key, None)
        self._update_basket()

    def _clear_picks(self):
        self.picks.clear()
        self._update_basket()

    def _unpick(self, key):
        self.picks.pop(key, None)
        self._update_basket()

    def _update_basket(self):
        if not self.batch:
            return
        self.rebuilding = True
        eligible = checked = 0
        for row in self.rows.get_children():
            if not row.item.batch_restriction:
                eligible += 1
                picked = row.item.key in self.picks
                checked += int(picked)
                row.check.set_active(picked)
        self.select_page.set_sensitive(eligible > 0 and not self.busy)
        self.select_page.set_inconsistent(0 < checked < eligible)
        self.select_page.set_active(eligible > 0 and checked == eligible)
        self.rebuilding = False
        for child in self.basket.get_children():
            child.destroy()
        chosen = list(self.picks.values())
        count = len(chosen)
        known = [p.size for p in chosen if p.size is not None]
        size = human_size(sum(known)) if known else "—"
        self.pick_total.set_text(f"已选 {count} 项")
        self.pick_count.set_text(f"本页已选 {checked} 项   ·   共选 {count} 项")
        self.pick_note.set_text(("已知包大小合计 " + size + "，实际释放空间可能不同。") if count
                                else "翻页、搜索或切换分类会保留选择。预装、自动安装和受保护的条目不可勾选。")
        self.batch_action.set_sensitive(bool(count))
        self.batch_scan.set_sensitive(bool(count))
        has_deb = any(p.source == "deb" for p in chosen)
        if not has_deb:
            self.batch_purge.set_active(False)
        self.batch_purge.set_sensitive(has_deb)
        for item in chosen:
            row = add(self.basket, styled(box(gap=9), "selectionrow"))
            picture(add(row, Gtk.Image()), item.icon, 30, self.scale)
            text = add(row, box(True, 1), True)
            add(text, label(item.title, "em", clip=True))
            add(text, label(f"{SOURCES[item.source]}  ·  {item.name}", "hint", clip=True))
            row.set_tooltip_text(item.name + "  " + item.version)
            add(row, button("window-close-symbolic", "", lambda k=item.key: self._unpick(k),
                            "icon", tip="从清单移除 " + item.title))
        if not chosen:
            add(self.basket, inset(styled(symbol("checkbox-symbolic", 38), "empty"), 0, 44, 12))
            add(self.basket, label("还没有选择软件", "hint", align=.5))
        self.basket.show_all()

    def _set_busy(self, value):
        self.busy = value
        self.select_page.set_sensitive(self.batch and not value and any(
            not row.item.batch_restriction for row in self.rows.get_children()))
        for node in (self.refresh_button, self.controls, self.search, self.sort_btn, self.rows,
                     self.batch_btn, self.batch_panel, self.batchbar, self.mark_btn, self.scan_btn,
                     self.update_btn):
            node.set_sensitive(not value)
        for btn, _count in self.nav.values():
            btn.set_sensitive(not value)
        self.prev.set_sensitive(not value and self.page > 0)
        self.next.set_sensitive(not value and (self.page + 1) * PAGE_SIZE < len(self.visible))

    def refresh(self, message=""):
        if self.busy:
            return
        self._set_busy(True)
        self.search.set_sensitive(True)
        if not self.items:
            self.search.grab_focus()
        self._status("正在读取软件清单…")
        self.problem.hide()
        self.stack.set_visible_child_name("loading")
        self._update_nav()
        background(catalog, lambda result: self._loaded(result, message), self._load_error)

    def _loaded(self, result, message):
        if self.closed:
            return
        self.items, self.notes = result
        old_count = len(self.picks)
        if old_count:
            self.picks = {i.key: i for i in self.items if i.key in self.picks
                          and not i.batch_restriction and i.version == self.picks[i.key].version}
        self.deb_index = {}
        for item in self.items:
            if item.source == "deb":
                base = item.name.partition(":")[0]
                self.deb_index[base + ":" + item.arch] = item
                self.deb_index[item.name] = item
                if item.arch == native_arch() or item.arch == "all":
                    self.deb_index[base] = item
        self.problem.set_visible(bool(self.notes))
        self._disk()
        self._set_busy(False)
        self._render(keep=True)
        if message:
            self._status(message)
        elif len(self.picks) < old_count:
            self._status("状态或版本变化的条目已从清单移除")
        elif self.notes:
            self._status("部分信息未能读取，点击左侧图标查看")
        if self.post_scan:
            removed, self.post_scan = self.post_scan, []
            self._scan(removed)

    def _load_error(self, error):
        if self.closed:
            return
        self._set_busy(False)
        self._render(keep=True)
        self._status("读取失败，按 F5 重试")
        self._report("无法读取软件清单", error)

    def _update_nav(self):
        for key, (btn, _count) in self.nav.items():
            context = btn.get_style_context()
            (context.add_class if key == self.group else context.remove_class)("active")

    def _navigate(self, key):
        if self.busy:
            return
        self.group = key
        if key in ("snap", "local", "all"):
            self.mark_filter = ""
        self.page = 0
        self._render()

    def _reset(self):
        self.search.set_text("")
        self.mark_filter = ""
        self.group, self.query, self.page, self.filter_before_search = "all", "", 0, None
        self._render()

    def _search(self, *_args):
        query = self.search.get_text().strip().casefold()
        if query == self.query:
            return
        if not self.query and query:
            self.filter_before_search = self.group, self.mark_filter
            self.mark_filter = ""
            self.group = "all"
        elif not query:
            self.group, self.mark_filter = self.filter_before_search or ("apps", "")
            self.filter_before_search = None
        self.query, self.page = query, 0
        if not self.busy:
            self._render()

    def _sort(self, index):
        self.page, self.sort_index = 0, index
        self.sort_text.set_text(SORTS[index])
        self._render()

    def _render(self, keep=False):
        words = self.query.split()
        self.mark_title.set_text(dict(MARKS)[self.mark_filter])
        candidates = [item for item in self.items if all(w in item.terms for w in words)
                      and (not self.mark_filter or self.mark_filter in item.groups)]
        for key, (_btn, count) in self.nav.items():
            count.set_text(f"{sum(key in item.groups for item in candidates):,}")
        self._update_nav()
        self.visible = [item for item in candidates if self.group in item.groups]

        def order(item):
            name = item.title.casefold()
            if self.sort_index == 1:
                return (item.size is None, -(item.size or 0), name)
            if self.sort_index == 2:
                return (name, item.name)
            if self.sort_index == 3:
                return (-int(item.installed_on.replace("-", "") or 0), name)
            match = 0
            if self.query:
                if self.query in (name, item.name.casefold()):
                    match = 0
                elif self.query in name or self.query in item.name.casefold() or any(
                        self.query == alias.casefold() for alias in item.aliases):
                    match = 1
                else:
                    match = 2
            return (match, not item.apps, item.source == "local", item.size is None,
                    -(item.size or 0), name)

        self.visible.sort(key=order)
        group_title = next(t for k, t, _ in GROUPS if k == self.group)
        self.heading.set_text("搜索结果" if self.query and self.group == "all" else group_title)
        self.count.set_text(f"{len(self.visible):,} 项")
        self._show_page(self.selected.key if keep and self.selected else None)

    def _move(self, step):
        if self.busy or not 0 <= self.page + step < self._page_count():
            return
        self.page += step
        self._show_page()
        self._focus_list()

    def _page_count(self):
        return max(1, (len(self.visible) + PAGE_SIZE - 1) // PAGE_SIZE)

    def _show_page(self, keep=None):
        self.rebuilding = True
        if keep:
            for index, item in enumerate(self.visible):
                if item.key == keep:
                    self.page = index // PAGE_SIZE
                    break
        self.page = min(self.page, self._page_count() - 1)
        start = self.page * PAGE_SIZE
        for row in self.rows.get_children():
            row.destroy()
        chosen = None
        for item in self.visible[start:start + PAGE_SIZE]:
            row = Gtk.ListBoxRow()
            row.item = item
            body = box(gap=10)
            row.add(body)
            if self.batch:
                row.check = add(body, Gtk.CheckButton())
                row.check.get_accessible().set_name("选择 " + item.title)
                row.check.set_sensitive(not item.batch_restriction)
                row.check.set_active(item.key in self.picks)
                row.check.connect("toggled", self._pick_one, item)
            icon = add(body, Gtk.Image())
            picture(icon, item.icon, 38, self.scale)
            text_area = add(body, box(True, 2), True)
            title_row = add(text_area, box(gap=6))
            add(title_row, label(item.title, "rowtitle", clip=True), True)
            if item.issue:
                add(title_row, styled(symbol("dialog-warning-symbolic", 15), "issue"))
            elif item.locked or (self.batch and item.batch_restriction):
                add(title_row, styled(symbol("changes-prevent-symbolic", 14), "empty"))
            subtitle = item.name if item.title != item.name else item.description or item.version
            if item.source == "local":
                subtitle = item.status + "  ·  " + item.location.replace(str(Path.home()), "~", 1)
            if item.issue:
                subtitle = f"{item.name}  ·  {item.status}"
            elif self.sort_index == 3:
                subtitle = (item.installed_on or "日期未知") + "  ·  " + subtitle
            elif item.apps and item.source != "local":
                subtitle = ORIGINS[item.origin] + "  ·  " + subtitle
            add(text_area, label(subtitle, "issue" if item.issue else "rowmeta", "small", clip=True))
            source = add(body, label(SOURCES[item.source], "hint", align=.5))
            source.set_size_request(55, -1)
            size = add(body, label(human_size(item.size), "space", align=1))
            size.set_size_request(90, -1)
            row.set_tooltip_text("\n".join(filter(None, (item.title, item.name if item.title != item.name else "",
                                                         item.version, item.description, item.evidence,
                                                         item.batch_restriction if self.batch else item.restriction))))
            self.rows.add(row)
            if keep == item.key:
                chosen = row
        self.rows.show_all()
        self.rebuilding = False
        n = len(self.visible)
        if n:
            self.stack.set_visible_child_name("items")
            self.rows.select_row(chosen or self.rows.get_row_at_index(0))
            self._status(f"第 {start+1:,}–{min(n, start+PAGE_SIZE):,} 项，共 {n:,} 项")
            self.scroller.get_vadjustment().set_value(0)
            if chosen:
                GLib.idle_add(self._scroll_to, chosen)
        else:
            self.stack.set_visible_child_name("empty")
            self.empty_title.set_text("没有匹配的软件" if self.query else "这个分类暂无条目")
            self.empty_hint.set_text("试试其他名称，或切换左侧分类。" if self.query else "可切换分类或按 F5 刷新。")
            self._status("没有可显示的条目")
            self._detail(None)
        self.pages.set_text(f"{self.page+1} / {self._page_count()}" if n else "")
        self.prev.set_sensitive(self.page > 0)
        self.next.set_sensitive(self.page + 1 < self._page_count())
        self._update_basket()

    def _scroll_to(self, row):
        if row.get_parent() == self.rows:
            adjust = self.scroller.get_vadjustment()
            adjust.clamp_page(row.get_allocation().y, row.get_allocation().y + row.get_allocated_height())
        return False

    def _selected(self, _list, row):
        if not self.rebuilding:
            self._detail(row.item if row else None)

    def _focus_list(self, *_args):
        if not self.busy:
            self._search()
            row = self.rows.get_selected_row()
            if row:
                row.grab_focus()

    def _key(self, _window, event):
        if self.busy:
            return False
        if event.keyval in (Gdk.KEY_f, Gdk.KEY_F) and event.state & Gdk.ModifierType.CONTROL_MASK:
            self.search.grab_focus()
            self.search.select_region(0, -1)
        elif event.keyval == Gdk.KEY_F5:
            self.refresh()
        elif event.keyval == Gdk.KEY_Escape and self.search.get_text():
            self.search.set_text("")
        elif event.keyval in (Gdk.KEY_Page_Up, Gdk.KEY_Page_Down) and event.state & Gdk.ModifierType.CONTROL_MASK:
            self._move(1 if event.keyval == Gdk.KEY_Page_Down else -1)
        else:
            return False
        return True

    def _before_close(self, *_args):
        if getattr(self, "executing", False):
            self._status("正在执行操作，请等待系统返回结果")
            return True
        return False

    def _close(self, *_args):
        self.closed = True
        Gtk.main_quit()

    def _notes(self):
        self._report("软件清单提示", "\n\n".join(self.notes))

    def _dialog(self, title):
        dialog = Gtk.Dialog(title=title, transient_for=self.window, modal=True,
                            destroy_with_parent=True)
        dialog.set_default_size(610, 420)
        content = inset(dialog.get_content_area(), 20, 16, 12)
        content.set_spacing(12)
        return dialog, content

    def _text(self, content, text):
        view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                            left_margin=12, right_margin=12, top_margin=10, bottom_margin=10)
        view.get_buffer().set_text(text)
        frame = add(content, scroll(view), True)
        frame.set_min_content_height(150)
        return view

    def _report(self, title, message):
        dialog, content = self._dialog(title)
        add(content, label(title, "brand"))
        self._text(content, message)
        self._copy_button(content, message)
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        dialog.show_all()
        dialog.run()
        dialog.destroy()

    def _copy_button(self, content, message):
        def copy():
            self._copy(message)
            copy_btn.set_tooltip_text("内容已复制")
            text.set_text("已复制")
        copy_btn = add(content, button("edit-copy-symbolic", "复制详情", copy, "flatbox"))
        text = copy_btn.get_child().get_children()[-1]
        copy_btn.set_halign(Gtk.Align.START)

    def _updates(self):
        if self.closed or self.busy:
            return
        if self.updates and not self.updates.closed:
            self.updates.dialog.present()
        else:
            self.updates = UpdateDialog(self)

    def _scan(self, targets):
        if self.closed or self.busy or targets == []:
            return
        ScanDialog(self, targets)

    def _start(self):
        if self.busy:
            return
        items = list(self.picks.values()) if self.batch else ([self.selected] if self.selected else [])
        if not items or any(p.batch_restriction if self.batch else p.restriction for p in items):
            return
        purge = (self.batch_purge if self.batch else self.purge).get_active()
        self._set_busy(True)
        self._status(f"正在检查所选 {len(items)} 项的卸载影响…")
        background(lambda: preview(items, purge, self.deb_index), self._confirm, self._preview_error)

    def _preview_error(self, error):
        if self.closed:
            return
        self._set_busy(False)
        self._status("预览失败，未执行卸载")
        self._report("无法预览卸载", error)

    def _confirm(self, plan):
        if self.closed:
            return
        if not plan.block:
            plan.block = authorization_problem()
        dialog, content = self._dialog("卸载预览")
        dialog.set_default_size(720, 548)
        debs = {p.name for p in plan.items if p.source == "deb"}
        snaps = len(plan.items) - len(debs)
        extra = [name for name in plan.affected if name not in debs]
        title = "无法执行当前计划" if plan.block else f"确认移除所选的 {len(plan.items)} 项软件"
        head = add(content, box(gap=10))
        add(head, label(title, "brand"), True)
        if debs:
            add(head, label(f"DEB  {len(debs)}", "chip"))
        if snaps:
            add(head, label(f"Snap  {snaps}", "chip"))
        summary = []
        if plan.block:
            summary.append(plan.block)
        else:
            if debs:
                summary.append("清除 DEB 系统配置。" if plan.purge else "保留 DEB 系统配置。")
            if plan.single:
                summary.append("将通过 dpkg 仅移除所选 DEB 包，保留依赖检查。已有的 APT 冲突仍需处理。")
            if snaps:
                summary.append("将移除各 Snap 的全部修订版。分组执行，已完成的操作不会自动撤销。")
            if extra:
                summary.append(f"还会一并移除 {len(extra)} 个包，包括 " + "、".join(extra[:5])
                               + (" 等。" if len(extra) > 5 else "。"))
        banner = add(content, label(" ".join(summary), "notice" if plan.block or extra or plan.single else "info", wrap=True))
        banner.set_max_width_chars(66)
        info = self._text(content, plan.log)
        info.set_monospace(False)
        self._copy_button(content, plan.log)
        dialog.add_button("关闭" if plan.block else "取消", Gtk.ResponseType.CANCEL)
        if plan.dependency_error:
            dialog.add_button("检查 dpkg 方案", Gtk.ResponseType.APPLY)
        if not plan.block:
            confirm = styled(dialog.add_button("确认卸载并清除配置" if plan.purge else "确认卸载",
                                               Gtk.ResponseType.OK), "danger")
            if extra or len(plan.items) > 1 or plan.single:
                agree = add(content, Gtk.CheckButton(label="我已核对全部目标、配置选项和连带影响"))
                confirm.set_sensitive(False)
                agree.connect("toggled", lambda ck: confirm.set_sensitive(ck.get_active()))
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.show_all()
        response = dialog.run()
        dialog.destroy()
        if plan.dependency_error and response == Gtk.ResponseType.APPLY:
            self._status("正在用 dpkg 检查所选软件包…")
            background(lambda: preview(plan.items, plan.purge, self.deb_index, True),
                       self._confirm, self._preview_error)
            return
        if response != Gtk.ResponseType.OK or plan.block:
            self._set_busy(False)
            self._status("预览未通过，未执行卸载" if plan.block else "已取消卸载")
            return
        self._execute(plan)

    def _execute(self, plan):
        self.executing = True
        dialog, content = self._dialog("卸载进度")
        dialog.set_default_size(680, 490)
        status = add(content, label("正在复查卸载计划…", "brand", wrap=True))
        status.set_max_width_chars(58)
        view = self._text(content, "")
        buf = view.get_buffer()
        close = dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        close.set_sensitive(False)
        dialog.set_deletable(False)
        dialog.connect("delete-event", lambda *_: self.executing)
        self._status(f"正在处理 {len(plan.items)} 项软件…")
        completed = []
        outcome = [""]

        def finish(_dialog, response):
            if self.executing or self.closed or not outcome[0]:
                return
            message, outcome[0] = outcome[0], ""
            if response == Gtk.ResponseType.APPLY:
                self.post_scan = list(completed)
            dialog.destroy()
            self._set_busy(False)
            self.refresh(message)

        dialog.connect("response", finish)
        dialog.show_all()

        def append(text):
            if self.closed or not self.executing:
                return False
            if text.startswith("\n["):
                status.set_text(text.split("]", 1)[0].strip() + "]  正在处理所选软件")
            buf.insert(buf.get_end_iter(), text)
            view.scroll_to_iter(buf.get_end_iter(), 0, False, 0, 0)
            return False

        def emit(text):
            GLib.idle_add(append, text)

        def done(result):
            code, successful, message = result
            completed.extend(successful)
            if any(item.source == "deb" for item in successful):
                direct = {p.name for p in successful if p.source == "deb"}
                completed.extend(self.deb_index[name] for name in plan.affected
                                 if name not in direct and name in self.deb_index)
            for item in completed:
                self.picks.pop(item.key, None)
            self.batch_purge.set_active(False)
            save_note = remember_removals(completed)
            append("\n" + message + "\n" + save_note)
            self.executing = False
            outcome[0] = message
            status.set_text(message)
            self._status(message)
            self._copy_button(content, buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True))
            if code:
                note = add(content, label("未完成的组可能已有部分变更。关闭后会重新读取清单。", "notice", wrap=True))
                note.set_max_width_chars(57)
            if completed:
                scan = dialog.add_button("扫描已卸载项的残留", Gtk.ResponseType.APPLY)
                styled(scan, "primary")
                scan.show()
            content.show_all()
            dialog.set_deletable(True)
            close.set_sensitive(True)
            dialog.set_default_response(Gtk.ResponseType.CLOSE)

        background(lambda: execute(plan, self.deb_index, emit), done, lambda error: done((1, [], error)))


def main():
    GLib.set_prgname("ubuntu-app-uninstaller")
    GLib.set_application_name(TITLE)
    Uninstaller()
    Gtk.main()


if __name__ == "__main__":
    main()
