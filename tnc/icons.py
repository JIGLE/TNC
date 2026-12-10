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
import json
import os
import re
import shutil
import threading
import time

from tnc import watcher

IX_PATH = os.environ.get("IX_APPS_PATH", "/ixapps")
URL_RE = re.compile(r"^https?://[^\s'\"<>\\]{1,2000}$")
APP_RE = re.compile(r"^[a-z]([-a-z0-9]*[a-z0-9])?$")
KEEP_BACKUPS = 10
LOCK = threading.Lock()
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
    if url is not None and not URL_RE.match(url):
        raise ValueError("the icon must be a web address starting with http:// or https://")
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
def load_wanted():
    data = watcher.load_json(wanted_path(), {})
    icons = data.get("icons") if isinstance(data, dict) else None
    return {k: v for k, v in (icons or {}).items() if APP_RE.match(str(k)) and URL_RE.match(str(v))}


def save_wanted(icons):
    path = wanted_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"icons": icons}, f, indent=2)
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
    """Remember the icon for an app and apply it now. url '' or None stops managing it."""
    if not APP_RE.match(name):
        raise ValueError("bad app name")
    wanted = load_wanted()
    if url:
        if not URL_RE.match(url):
            raise ValueError("the icon must be a web address starting with http:// or https://")
        changed = apply(name, url, ix)
        wanted[name] = url
    else:
        wanted.pop(name, None)
        own, _ = current(name, ix)
        # Only a custom app's icon is ours to take away: a catalog app's own icon would be lost for good.
        changed = apply(name, None, ix) if isinstance(own, str) and is_custom(_read(per_app_path(name, ix))) else []
    save_wanted(wanted)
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
