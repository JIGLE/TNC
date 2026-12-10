"""Custom app icons for TrueNAS SCALE.

TrueNAS keeps each app's metadata in two places, and the Apps page reads the second:

  <ix>/app_configs/<app>/metadata.yaml   the source of truth, one file per app
  <ix>/metadata.yaml                     one file for all apps, rebuilt from the first

An icon is the line `icon: <url>` inside the app's `metadata:` block. TrueNAS rewrites the
first file when an app is (re)installed and rebuilds the second one on most app actions, so a
hand-added icon disappears. This module sets the icon in both files, keeps a copy of every file
before changing it, and puts the icon back whenever TrueNAS removes it.

Standard library only, so the YAML is edited as text: one line, nothing else is touched.
"""
import base64
import binascii
import json
import os
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from tnc import watcher

IX_PATH = os.environ.get("IX_APPS_PATH", "/ixapps")
URL_RE = re.compile(r"^https?://[^\s'\"<>\\]{1,2000}$")
APP_RE = re.compile(r"^[a-z]([-a-z0-9]*[a-z0-9])?$")
KEEP_BACKUPS = 10
LOCK = threading.Lock()
MAX_EMBED = 100 * 1024   # biggest image we put inside TrueNAS's metadata file
DATA_RE = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=]+)$")
ABSENT = object()  # the file, or the app inside it, does not exist (different from "no icon")


# ------------------------------------------------------------------ paths
def per_app_path(name, ix=None):
    return os.path.join(ix or IX_PATH, "app_configs", name, "metadata.yaml")


def combined_path(ix=None):
    return os.path.join(ix or IX_PATH, "metadata.yaml")


def wanted_path():
    return os.path.join(os.path.dirname(watcher.CONFIG_PATH) or ".", "icons.json")


def backup_dir():
    return os.path.join(os.path.dirname(watcher.CONFIG_PATH) or ".", "icon-backups")


def available(ix=None):
    return os.path.isdir(os.path.join(ix or IX_PATH, "app_configs"))


# ---------------------------------------------------------------- images
def sniff(data):
    """The image type of the bytes, or None. Never trusts a file name or a Content-Type."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    head = data[:1000].lstrip().lower()
    if head.startswith((b"<svg", b"<?xml")) and b"<svg" in data[:1000].lower():
        return "image/svg+xml"
    return None


def to_data_uri(data):
    mime = sniff(data)
    if not mime or len(data) > MAX_EMBED:
        return None
    return "data:%s;base64,%s" % (mime, base64.b64encode(data).decode())


def valid_icon(value):
    """An icon is a web address, or a small image embedded as a data: address."""
    if not isinstance(value, str):
        return False
    if URL_RE.match(value):
        return True
    m = DATA_RE.match(value)
    if not m or len(value) > MAX_EMBED * 4 // 3 + 64:
        return False
    try:
        data = base64.b64decode(m.group(2), validate=True)
    except (binascii.Error, ValueError):
        return False
    return sniff(data) is not None and len(data) <= MAX_EMBED


# ----------------------------------------- finding an icon on an app's web page
def fetch(url, limit, timeout=5):
    """GET a page or image over http(s). Raises ValueError/OSError on any problem."""
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("only http and https addresses work")
    req = urllib.request.Request(url, headers={"User-Agent": "TNC-Companion", "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("too large")
    return data


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "link":
            self.links.append(dict(attrs))


def find_page_icons(page_url, get=fetch, limit=6):
    """Look for the icon an app's web page declares, plus /favicon.ico.

    Returns {"candidates": [{"url", "mime", "bytes", "data"}], "error": str|None}. `data` is a
    data: address when the image is small enough to embed, otherwise None.
    """
    found, error = [], None
    try:
        parser = _Links()
        parser.feed(get(page_url, 512 * 1024).decode("utf-8", "replace"))
        for link in parser.links:
            rel = (link.get("rel") or "").lower().split()
            href = (link.get("href") or "").strip()
            if href and any(t in ("icon", "apple-touch-icon", "apple-touch-icon-precomposed", "mask-icon") for t in rel):
                m = re.match(r"(\d+)x(\d+)", (link.get("sizes") or "").lower())
                size = int(m.group(1)) * int(m.group(2)) if m else 0
                touch = 1 if any(t.startswith("apple-touch-icon") for t in rel) else 0
                found.append((-touch, -size, urllib.parse.urljoin(page_url, href)))
    except (OSError, ValueError) as e:
        error = "could not read the page: %s" % e
    found.sort()
    urls = [u for _, _, u in found]
    root = urllib.parse.urlsplit(page_url)
    urls.append("%s://%s/favicon.ico" % (root.scheme, root.netloc))
    out, seen = [], set()
    for u in urls:
        if u in seen or len(out) >= limit:
            continue
        seen.add(u)
        try:
            data = get(u, 512 * 1024)
        except (OSError, ValueError):
            continue
        mime = sniff(data)
        if mime:
            out.append({"url": u, "mime": mime, "bytes": len(data), "data": to_data_uri(data)})
    return {"candidates": out, "error": error if not out else None}


# -------------------------------------------------------- the one-line edit
def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _block_end(lines, i):
    """Index just past the block that starts at the key on line i."""
    base = _indent(lines[i])
    j = i + 1
    while j < len(lines) and (not lines[j].strip() or _indent(lines[j]) > base):
        j += 1
    return j


def _find_block(lines, path):
    """Locate nested keys such as ['companion', 'metadata']. Returns (line, end, child indent) or None."""
    start, end, indent, idx = 0, len(lines), 0, None
    for key in path:
        want = " " * indent + key + ":"
        found = next((i for i in range(start, end) if lines[i].rstrip() == want), None)
        if found is None:
            return None
        idx, start, end = found, found + 1, _block_end(lines, found)
        # the children are indented by whatever the first child uses
        indent = next((_indent(lines[k]) for k in range(start, end) if lines[k].strip()), indent + 2)
    return idx, end, indent


def _quote(url):
    return "'" + url.replace("'", "''") + "'"


def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    return value


def get_icon(text, path):
    """The icon set under the given block, or None. Raises KeyError if the block is missing."""
    lines = text.split("\n")
    block = _find_block(lines, path)
    if not block:
        raise KeyError(path)
    idx, end, indent = block
    for i in range(idx + 1, end):
        if _indent(lines[i]) == indent and lines[i][indent:].startswith("icon:"):
            return _unquote(lines[i][indent + 5:]) or None
    return None


def set_icon(text, path, url):
    """Return the text with the icon set (or removed when url is None). Nothing else changes."""
    lines = text.split("\n")
    block = _find_block(lines, path)
    if not block:
        raise KeyError(path)
    idx, end, indent = block
    new = " " * indent + "icon: " + _quote(url) if url else None
    for i in range(idx + 1, end):
        if _indent(lines[i]) == indent and lines[i][indent:].startswith("icon:"):
            if new is None:
                del lines[i]
            else:
                lines[i] = new
            return "\n".join(lines)
    if new is not None:
        lines.insert(idx + 1, new)
    return "\n".join(lines)


def is_custom(text):
    return re.search(r"^custom_app:\s*true\s*$", text, re.M) is not None


def get_value(text, path, key):
    """A plain `key: value` line directly inside the block, or None."""
    lines = text.split("\n")
    block = _find_block(lines, path)
    if not block:
        return None
    idx, end, indent = block
    for i in range(idx + 1, end):
        if _indent(lines[i]) == indent and lines[i][indent:].startswith(key + ":"):
            return _unquote(lines[i][indent + len(key) + 1:]) or None
    return None


# ------------------------------------------------------------ files, safely
def _read(path):
    with open(path) as f:
        return f.read()


def _backup(path, label):
    d = backup_dir()
    os.makedirs(d, exist_ok=True)
    shutil.copy2(path, os.path.join(d, "%s-%d.bak" % (label, int(time.time() * 1000))))
    old = sorted(n for n in os.listdir(d) if n.startswith(label + "-") and n.endswith(".bak"))
    for n in old[:-KEEP_BACKUPS]:
        os.remove(os.path.join(d, n))


def _write(path, text):
    """Replace the file atomically, keeping its permissions and owner."""
    st = os.stat(path)
    tmp = path + ".tnc-tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, st.st_mode & 0o777)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _targets(name, ix):
    return (("app", per_app_path(name, ix), ["metadata"]),
            ("all", combined_path(ix), [name, "metadata"]))


def current(name, ix=None):
    """(icon in the app's own file, icon in the combined file). None = no icon line, ABSENT = no such entry."""
    out = []
    for _, path, keys in _targets(name, ix):
        try:
            out.append(get_icon(_read(path), keys))
        except (OSError, KeyError):
            out.append(ABSENT)
    return tuple(out)


def apply(name, url, ix=None):
    """Set (or remove) the icon in both files. Returns the files that changed."""
    if not APP_RE.match(name):
        raise ValueError("bad app name")
    if url is not None and not valid_icon(url):
        raise ValueError("the icon must be a web address starting with http:// or https://, or a small image (under 100 KB)")
    if not os.path.exists(per_app_path(name, ix)):
        raise ValueError("TrueNAS has no app called %r" % name)
    changed = []
    with LOCK:
        for label, path, keys in _targets(name, ix):
            if not os.path.exists(path):
                continue
            text = _read(path)
            try:
                new = set_icon(text, keys, url)
            except KeyError:
                continue  # the combined file may not list the app yet; TrueNAS adds it from the first file
            if new != text:
                _backup(path, name if label == "app" else "all-apps")
                _write(path, new)
                changed.append(label)
    return changed


# ---------------------------------------------------------- what we manage
def _load_store():
    data = watcher.load_json(wanted_path(), {})
    return data if isinstance(data, dict) else {}


def load_wanted():
    icons = _load_store().get("icons")
    return {k: v for k, v in (icons or {}).items() if APP_RE.match(str(k)) and valid_icon(v)}


def load_originals():
    """What each managed app's icon was before we first changed it (None = it had none)."""
    originals = _load_store().get("originals")
    return originals if isinstance(originals, dict) else {}


def save_wanted(icons, originals=None):
    path = wanted_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"icons": icons, "originals": load_originals() if originals is None else originals}, f, indent=2)
    os.replace(tmp, path)


def list_apps(ix=None):
    wanted = load_wanted()
    apps = []
    base = os.path.join(ix or IX_PATH, "app_configs")
    for name in sorted(os.listdir(base)):
        path = per_app_path(name, ix)
        if not os.path.isfile(path):
            continue
        try:
            text = _read(path)
        except OSError:
            continue
        own, shown = current(name, ix)
        apps.append({"name": name,
                     "title": get_value(text, ["metadata"], "title") or name,
                     "custom": is_custom(text),
                     "icon": shown if isinstance(shown, str) else own,
                     "wanted": wanted.get(name),
                     "applied": name in wanted and own == wanted[name] and shown in (wanted[name], ABSENT)})
    return apps


def set_wanted(name, url, ix=None):
    """Remember the icon for an app and apply it now.

    url '' or None stops managing the app and puts back the icon it had before we touched it.
    """
    if not APP_RE.match(name):
        raise ValueError("bad app name")
    wanted, originals = load_wanted(), load_originals()
    own, _ = current(name, ix)
    if url:
        if name not in wanted and name not in originals:
            originals[name] = own if isinstance(own, str) else None  # first change: remember what was there
        changed = apply(name, url, ix)
        wanted[name] = url
    else:
        wanted.pop(name, None)
        if name in originals:
            before = originals.pop(name)
            changed = apply(name, before if isinstance(before, str) and valid_icon(before) else None, ix) \
                if isinstance(own, str) or before else []
        elif isinstance(own, str) and is_custom(_read(per_app_path(name, ix))):
            changed = apply(name, None, ix)  # set by an older version, which kept no record: a custom app had none
        else:
            changed = []
    save_wanted(wanted, originals)
    return changed


def reapply(ix=None, log=lambda m: None):
    """Put back any managed icon that TrueNAS removed. Returns the apps that were fixed."""
    fixed = []
    for name, url in load_wanted().items():
        if not os.path.exists(per_app_path(name, ix)):
            continue  # app is gone (or being reinstalled); the icon comes back when it reappears
        own, shown = current(name, ix)
        if own != url or shown not in (url, ABSENT):
            try:
                apply(name, url, ix)
                fixed.append(name)
                log("icons: restored the icon of %s" % name)
            except (OSError, ValueError) as e:
                log("icons: could not restore the icon of %s: %s" % (name, e))
    return fixed


class Keeper(threading.Thread):
    """Checks once a minute that the icons are still in place."""

    def __init__(self, seconds=60):
        super().__init__(daemon=True, name="icons")
        self.seconds = seconds

    def run(self):
        while True:
            try:
                if available() and load_wanted():
                    reapply(log=watcher.log)
            except Exception as e:  # never let the thread die
                watcher.log("icons: unexpected error: %s" % e)
            time.sleep(self.seconds)
