#!/usr/bin/env python3
"""TrueNAS Companion watcher: tells your channels when something you run has an update.

Standard library only, so it runs in a plain `python:3-alpine` container.

Each "watch" has a source (Steam build, Docker image digest, GitHub release) and a
list of channels. The last seen value of each watch is stored in the state file.
When it changes, every channel on the watch gets a message. A source that keeps
failing is reported too, so the watcher never goes quiet without telling you.
"""
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from tnc import truenas

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/data/config.json")
STATE_PATH = os.environ.get("STATE_PATH", "/data/state.json")
TIMEOUT = 20
UA = "truenas-companion-watcher/0.1"


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def http(url, data=None, headers=None, method=None):
    h = {"User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.status, dict(r.headers), r.read()


def get_json(url, headers=None):
    return json.loads(http(url, headers=headers)[2].decode("utf-8"))


def post_json(url, payload, headers=None):
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    return http(url, data=json.dumps(payload).encode("utf-8"), headers=h, method="POST")


# ---------------------------------------------------------------- sources
def source_steam(w):
    """Public-branch build ID of a Steam app, from the SteamCMD info API."""
    app = str(w["app_id"])
    base = os.environ.get("STEAM_API", "https://api.steamcmd.net/v1/info")
    d = get_json("%s/%s" % (base, app))
    try:
        branch = w.get("branch", "public")
        return str(d["data"][app]["depots"]["branches"][branch]["buildid"])
    except (KeyError, TypeError):
        raise RuntimeError("no build ID in Steam response (status=%s)" % d.get("status"))


# Dedicated-server app -> the game's app, where the patch notes are posted.
NEWS_APP_FOR = {"4019830": "1374490"}  # RuneScape: Dragonwilds


def clean_notes(text, max_lines=2, max_len=140):
    """Turn a Steam news body (BBCode / light markup) into up to two short plain lines."""
    text = re.sub(r"\[img\].*?\[/img\]|\[previewyoutube[^\]]*\].*?\[/previewyoutube\]", " ", text, flags=re.S | re.I)
    text = re.sub(r"\[url=[^\]]*\](.*?)\[/url\]", r"\1", text, flags=re.S | re.I)
    text = re.sub(r"\[/?(?:b|i|u|s|strike|spoiler|noparse|code)\]", "", text, flags=re.I)  # inline: no line break
    text = re.sub(r"\[/?[a-z0-9*]+(?:=[^\]]*)?\]", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"https?://\S+", "", text)
    out = []
    for line in text.splitlines():
        line = re.sub(r"[#*_`>]+", "", line)
        line = re.sub(r"\s+", " ", line).strip(" -:|")
        if len(line) < 12:  # skips stray bullets and one-word headings
            continue
        if len(line) > max_len:
            line = line[:max_len].rsplit(" ", 1)[0].rstrip(",;:") + "..."
        out.append(line)
        if len(out) == max_lines:
            break
    return out


def latest_news(w):
    """Newest Steam news post for the watch's game: {title, url, lines}, or None.

    Best effort: Steam does not expose a game version, but patch notes carry it in the title.
    Any failure just means the message goes out without the extra part.
    """
    app = str(w.get("news_app_id") or NEWS_APP_FOR.get(str(w.get("app_id")), ""))
    if w.get("source") != "steam" or not app:
        return None
    try:
        base = os.environ.get("STEAM_NEWS_API", "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/")
        d = get_json("%s?appid=%s&count=5&maxlength=1500&format=json" % (base, urllib.parse.quote(app)))
        items = d["appnews"]["newsitems"]
        items = [i for i in items if i.get("feedname") == "steam_community_announcements"] or items
        if not items:
            return None
        i = items[0]
        return {"title": i["title"], "url": i["url"], "lines": clean_notes(i.get("contents") or "")}
    except Exception as e:
        log("news lookup failed: %s" % e)
        return None


def running_build(w):
    """Build ID the game server has installed, read from its Steam appmanifest, or None.

    Needs the server's folder mounted read-only and `manifest_path` set on the watch.
    Any problem (no path, file missing, no buildid) just means "unknown".
    """
    path = w.get("manifest_path")
    if not path:
        return None
    try:
        with open(path, errors="replace") as f:
            m = re.search(r'"buildid"\s+"(\d+)"', f.read())
        return m.group(1) if m else None
    except OSError as e:
        log("%s: cannot read %s: %s" % (w.get("name"), path, e))
        return None


def _split_image(image):
    """'owner/name:tag' -> (registry, repo, tag). Docker Hub and ghcr.io only."""
    tag = "latest"
    if ":" in image.rsplit("/", 1)[-1]:
        image, tag = image.rsplit(":", 1)
    parts = image.split("/")
    if parts[0] == "ghcr.io":
        return "ghcr.io", "/".join(parts[1:]), tag
    if parts[0] in ("docker.io", "registry-1.docker.io"):
        parts = parts[1:]
    if len(parts) == 1:
        parts = ["library"] + parts
    return "docker.io", "/".join(parts), tag


def source_image(w):
    """Digest of an image tag in its registry. Changes when the tag is re-pushed."""
    registry, repo, tag = _split_image(w["image"])
    if registry == "ghcr.io":
        host, token_url = "https://ghcr.io", "https://ghcr.io/token?scope=repository:%s:pull" % repo
    else:
        host = "https://registry-1.docker.io"
        token_url = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:%s:pull" % repo
    token = get_json(token_url).get("token")
    accept = ",".join([
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ])
    _, headers, _ = http("%s/v2/%s/manifests/%s" % (host, repo, tag),
                         headers={"Authorization": "Bearer %s" % token, "Accept": accept},
                         method="HEAD")
    digest = {k.lower(): v for k, v in headers.items()}.get("docker-content-digest")
    if not digest:
        raise RuntimeError("registry returned no digest")
    return digest


def source_github(w):
    """Latest release tag of a GitHub repository."""
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer %s" % os.environ["GITHUB_TOKEN"]
    d = get_json("https://api.github.com/repos/%s/releases/latest" % w["repo"], headers)
    return str(d["tag_name"])


SOURCES = {"steam": source_steam, "image": source_image, "github": source_github}


# --------------------------------------------------------------- channels
def send_discord(ch, title, text):
    post_json(ch["webhook_url"], {
        "username": ch.get("username", "Companion"),
        "embeds": [{"title": title, "description": text, "color": 0xF0B04A}],
    })


def send_telegram(ch, title, text):
    post_json("https://api.telegram.org/bot%s/sendMessage" % ch["bot_token"],
              {"chat_id": ch["chat_id"], "text": "%s\n%s" % (title, text)})


def send_ntfy(ch, title, text):
    server = ch.get("server", "https://ntfy.sh").rstrip("/")
    headers = {"Title": title}
    if ch.get("token"):
        headers["Authorization"] = "Bearer %s" % ch["token"]
    http("%s/%s" % (server, ch["topic"]), data=text.encode("utf-8"), headers=headers, method="POST")


def send_webhook(ch, title, text):
    """Generic JSON webhook. Handy for bridges to WhatsApp, Matrix, Home Assistant, ..."""
    post_json(ch["url"], {"title": title, "text": text}, ch.get("headers"))


def send_slack(ch, title, text):
    post_json(ch["webhook_url"], {"text": "*%s*\n%s" % (title, text)})


def send_email(ch, title, text):
    import smtplib
    import ssl
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = title, ch["from"], ch["to"]
    msg.set_content(text)
    host, port, security = ch["host"], int(ch.get("port") or 587), ch.get("security", "starttls")
    ctx = ssl.create_default_context()
    smtp = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=ctx) if security == "ssl" else smtplib.SMTP(host, port, timeout=TIMEOUT)
    with smtp:
        if security == "starttls":
            smtp.starttls(context=ctx)
        if ch.get("username"):
            smtp.login(ch["username"], ch.get("password", ""))
        smtp.send_message(msg)


CHANNELS = {"discord": send_discord, "telegram": send_telegram, "ntfy": send_ntfy,
            "slack": send_slack, "email": send_email, "webhook": send_webhook}


def _f(key, label, required=False, secret=False, default=None, placeholder="", options=None, kind="text"):
    return {"key": key, "label": label, "required": required, "secret": secret, "default": default,
            "placeholder": placeholder, "options": options, "kind": kind}


# What the UI shows and what validation requires. Secret fields are never sent back to the browser.
CHANNEL_SCHEMA = {
    "discord": {"label": "Discord", "fields": [
        _f("webhook_url", "Webhook URL", True, True, placeholder="https://discord.com/api/webhooks/..."),
        _f("username", "Bot name", default="Companion")]},
    "telegram": {"label": "Telegram", "fields": [
        _f("bot_token", "Bot token", True, True, placeholder="123456:ABC..."),
        _f("chat_id", "Chat ID", True, placeholder="-1001234567890")]},
    "ntfy": {"label": "ntfy", "fields": [
        _f("server", "Server", default="https://ntfy.sh"),
        _f("topic", "Topic", True, placeholder="homelab-updates"),
        _f("token", "Access token (optional)", secret=True)]},
    "slack": {"label": "Slack", "fields": [
        _f("webhook_url", "Incoming webhook URL", True, True, placeholder="https://hooks.slack.com/services/...")]},
    "email": {"label": "Email", "fields": [
        _f("host", "SMTP server", True, placeholder="smtp.example.com"),
        _f("port", "Port", default=587, kind="int"),
        _f("security", "Security", default="starttls", options=["starttls", "ssl", "none"]),
        _f("username", "Username (optional)"),
        _f("password", "Password (optional)", secret=True),
        _f("from", "From address", True, placeholder="nas@example.com"),
        _f("to", "To address", True, placeholder="me@example.com")]},
    "webhook": {"label": "Generic webhook", "fields": [
        _f("url", "URL", True, True, placeholder="http://bridge.local:8080/send")]},
}

SOURCE_SCHEMA = {
    "steam": {"label": "Steam build", "field": _f("app_id", "Steam app ID", True, placeholder="4019830", kind="int"),
              "hint": "Public-branch build ID from Steam. Best for game servers: it is what the server actually downloads."},
    "image": {"label": "Docker image", "field": _f("image", "Image and tag", True, placeholder="lloesche/valheim-server:latest"),
              "hint": "Watches the image digest on Docker Hub or ghcr.io. Does not see patches a container downloads itself."},
    "github": {"label": "GitHub release", "field": _f("repo", "Repository", True, placeholder="restic/restic"),
               "hint": "Latest release tag of a GitHub repository."},
}


def notify(cfg, names, title, text):
    """Send to each channel. Returns how many deliveries succeeded."""
    sent = 0
    for name in names:
        ch = cfg["channels"].get(name)
        if ch is None:
            log("watch references unknown channel %r" % name)
            continue
        try:
            CHANNELS[ch["type"]](ch, title, text)
            log("sent to %s" % name)
            sent += 1
        except Exception as e:  # one broken channel must not stop the others
            log("FAILED to send to %s: %s" % (name, e))
    return sent


# ------------------------------------------------------------------- core
DEFAULT_MESSAGE = "**{app} has updated.**\n{notes}\n-# Server build {old} \u2192 {new}{running}"


def format_notes(news):
    """Markdown for the {notes} placeholder: a linked title and one or two summary lines."""
    if not news:
        return ""
    out = ["[%s](%s)" % (news["title"], news["url"])]
    out += ["> " + line for line in news["lines"]]
    return "\n".join(out)


def format_running(running, latest):
    """Text for the {running} placeholder; empty when the running build is unknown."""
    if not running:
        return ""
    return " \u00b7 running build %s%s" % (running, "" if running == str(latest) else " (restart to update)")


def render(template, w, old, new, notes="", running=""):
    text = template.replace("{app}", w["name"]).replace("{old}", str(old)).replace("{new}", str(new))
    return text.replace("{notes}", notes).replace("{running}", running)


RESTART_DEFAULT_DELAY = 15  # minutes


def restart_delay(w):
    try:
        return max(0, int(w.get("restart_delay_minutes", RESTART_DEFAULT_DELAY)))
    except (TypeError, ValueError):
        return RESTART_DEFAULT_DELAY


def schedule_restart(cfg, w, st, build, now=None):
    """After an update: plan a restart of the watch's TrueNAS app. Returns a note for the message, or ''."""
    app = w.get("restart_app")
    if not app:
        return ""
    if not truenas.configured(cfg):
        log("%s: restart_app is set but the TrueNAS address and API key are not" % w["name"])
        return ""
    delay = restart_delay(w)
    st["restart_due"] = {"build": str(build), "at": int((time.time() if now is None else now) + delay * 60)}
    return "\n-# Restarting %s automatically in %d minutes to apply it." % (app, delay) if delay else \
           "\n-# Restarting %s automatically to apply it." % app


def process_restarts(cfg, state, now=None):
    """Restart apps whose delay has passed. At most once per build, and never if already on it."""
    now = time.time() if now is None else now
    for w in cfg["watches"]:
        st = state.get(w["name"]) or {}
        due = st.get("restart_due")
        if not due or now < due["at"] or not w.get("restart_app"):
            continue
        app, build = w["restart_app"], due["build"]
        st.pop("restart_due", None)
        if st.get("restart_attempted") == build:
            continue
        running = running_build(w)
        if running == build:
            log("%s: already running build %s, no restart needed" % (w["name"], build))
            continue
        st["restart_attempted"] = build  # recorded first: a crash must never cause a restart loop
        try:
            save_state(state)
        except OSError as e:
            log("could not save state before restarting: %s" % e)
        try:
            truenas.restart_app(cfg, app)
        except Exception as e:
            text = "Could not restart %s for build %s: %s" % (app, build, e)
            log(text)
            sent = notify(cfg, w["channels"], "%s: restart failed" % w["name"], text)
            record(state, w["name"], "alert", text, sent)
            continue
        text = "Restarting %s now to apply build %s." % (app, build)
        log(text)
        sent = notify(cfg, w["channels"], "%s: restarting" % w["name"], text)
        record(state, w["name"], "restart", text, sent)


def next_restart_seconds(state, now=None):
    """Seconds until the nearest planned restart, or None."""
    now = time.time() if now is None else now
    dues = [v["restart_due"]["at"] for k, v in state.items() if isinstance(v, dict) and v.get("restart_due")]
    return max(5, min(dues) - now) if dues else None


def record(state, watch, kind, text, delivered):
    """Keep the last 50 things that happened, newest first, for the UI."""
    events = state.setdefault("_events", [])
    events.insert(0, {"ts": int(time.time()), "watch": watch, "kind": kind, "text": text, "delivered": delivered})
    del events[50:]


def check(cfg, state):
    default_tpl = cfg.get("message") or DEFAULT_MESSAGE
    fail_after = int(cfg.get("alert_after_failures", 3))
    for w in cfg["watches"]:
        if not w.get("enabled", True):
            continue
        name = w["name"]
        st = state.setdefault(name, {"value": None, "failures": 0, "alerted": False})
        st["last_check"] = int(time.time())
        try:
            value = SOURCES[w["source"]](w)
        except Exception as e:
            st["failures"] += 1
            st["last_error"] = str(e)
            log("%s: check failed (%d): %s" % (name, st["failures"], e))
            if st["failures"] >= fail_after and not st["alerted"]:
                st["alerted"] = True
                text = "The %s check has failed %d times in a row: %s" % (w["source"], st["failures"], e)
                sent = notify(cfg, w["channels"], "%s: update check is failing" % name, text)
                record(state, name, "alert", text, sent)
            continue
        st["last_error"] = None
        if st["alerted"]:
            sent = notify(cfg, w["channels"], "%s: update check recovered" % name, "The check works again.")
            record(state, name, "recovered", "The check works again.", sent)
        st["failures"], st["alerted"] = 0, False
        old = st["value"]
        if old is None:
            st["value"] = value
            log("%s: baseline %s" % (name, value))
            record(state, name, "baseline", "Now watching, current: %s" % value, 0)
            if cfg.get("notify_on_first_run", False):
                notify(cfg, w["channels"], "%s is being watched" % name, "Current: %s" % value)
        elif value != old:
            log("%s: %s -> %s" % (name, old, value))
            tpl = w.get("message") or default_tpl
            news = latest_news(w)
            notes = format_notes(news)
            text = render(tpl, w, old, value, notes, format_running(running_build(w), value))
            if notes and "{notes}" not in tpl:  # custom message without {notes}: keep it, add notes after
                text += "\n" + notes
            text = re.sub(r"\n{3,}", "\n\n", text).replace("\n\n-#", "\n-#").strip()
            restart_note = schedule_restart(cfg, w, st, value)
            text += restart_note
            sent = notify(cfg, w["channels"], "%s updated" % name, text)
            record(state, name, "update", "%s -> %s" % (old, value), sent)
            if sent or not w["channels"]:
                st["value"] = value
                st["last_change"] = {"ts": int(time.time()), "old": old, "new": value}
                running = running_build(w)
                if running and running != str(value):
                    st["awaiting_restart"] = True
            else:
                log("%s: no channel accepted the message, will retry next check" % name)
        else:
            log("%s: unchanged (%s)" % (name, value))
            if st.get("awaiting_restart") and running_build(w) == str(value):
                title = "%s: now running the latest build" % name
                text = "%s is running build %s." % (name, value)
                sent = notify(cfg, w["channels"], title, text)
                record(state, name, "applied", text, sent)
                if sent or not w["channels"]:
                    st.pop("awaiting_restart", None)
    process_restarts(cfg, state)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_PATH)  # atomic: a crash can't leave a half-written state file


PLACEHOLDER = "PASTE_YOUR_WEBHOOK_URL_HERE"
CHANNEL_REQUIRED = {t: [f["key"] for f in d["fields"] if f["required"]] for t, d in CHANNEL_SCHEMA.items()}
SOURCE_REQUIRED = {t: [d["field"]["key"]] for t, d in SOURCE_SCHEMA.items()}


def validate(cfg):
    problems = []
    for name, ch in cfg.get("channels", {}).items():
        kind = ch.get("type")
        if kind not in CHANNELS:
            problems.append("channel %r has unknown type %r" % (name, kind))
            continue
        for key in CHANNEL_REQUIRED[kind]:
            if not ch.get(key):
                problems.append("channel %r is missing %r" % (name, key))
            elif ch[key] == PLACEHOLDER:
                problems.append("channel %r still has the placeholder %r: put your real value there" % (name, key))
    for w in cfg.get("watches", []):
        kind = w.get("source")
        if kind not in SOURCES:
            problems.append("watch %r has unknown source %r" % (w.get("name"), kind))
        else:
            for key in SOURCE_REQUIRED[kind]:
                if not w.get(key):
                    problems.append("watch %r is missing %r" % (w.get("name"), key))
        if w.get("restart_app") and w.get("source") != "steam":
            problems.append("watch %r: restart_app only works on a Steam watch" % w.get("name"))
        for c in w.get("channels", []):
            if c not in cfg.get("channels", {}):
                problems.append("watch %r uses undefined channel %r" % (w.get("name"), c))
    return problems


def starter_config():
    """First-run config. The Discord webhook comes from DISCORD_WEBHOOK_URL when set."""
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip() or PLACEHOLDER
    return {
        "interval_minutes": 15,
        "alert_after_failures": 3,
        "notify_on_first_run": False,
        "channels": {"discord": {"type": "discord", "webhook_url": webhook, "username": "Dragonwilds Server"}},
        "watches": [{"name": "dragonwilds-server", "source": "steam", "app_id": 4019830, "channels": ["discord"]}],
    }


def write_starter(path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # never overwrite, keep it private
    with os.fdopen(fd, "w") as f:
        json.dump(starter_config(), f, indent=2)
        f.write("\n")


def apply_env(cfg):
    """DISCORD_WEBHOOK_URL, when set to a real value, wins over the file's Discord webhook.

    This lets you change the webhook from the TrueNAS app settings without touching the file.
    """
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if url and url != PLACEHOLDER:
        for ch in cfg.get("channels", {}).values():
            if isinstance(ch, dict) and ch.get("type") == "discord":
                ch["webhook_url"] = url
    return cfg


def read_config():
    """Returns (config, problems). Never raises on a missing or broken file."""
    try:
        cfg = load_json(CONFIG_PATH, None)
    except ValueError as e:
        return None, ["%s is not valid JSON: %s" % (CONFIG_PATH, e)]
    if cfg is None:
        return None, ["no config at %s" % CONFIG_PATH]
    apply_env(cfg)
    return cfg, validate(cfg)


def wait_for_config(wait=True, sleep=time.sleep, retry_seconds=30):
    """Return a valid config. Creates a starter file if none exists.

    With wait=True a missing or invalid config is logged and re-checked, instead of
    exiting, so the container does not crash-loop while you edit it.
    """
    created = False
    while True:
        cfg, problems = read_config()
        if cfg is None and not os.path.exists(CONFIG_PATH) and not created:
            try:
                write_starter(CONFIG_PATH)
                created = True
                log("created a starter config at %s" % CONFIG_PATH)
                continue
            except OSError as e:
                problems = ["could not create %s: %s" % (CONFIG_PATH, e)]
        if not problems:
            return cfg
        msg = "config not ready:\n  " + "\n  ".join(problems)
        if not wait:
            sys.exit(msg)
        log(msg + "\n  (checking again in %d s)" % retry_seconds)
        sleep(retry_seconds)


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_PATH) or ".", exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG_PATH)  # atomic: the watcher never reads a half-written file


class Runner(threading.Thread):
    """Runs the checks in the background. A bad config pauses it and shows up in the UI."""

    def __init__(self):
        super().__init__(daemon=True, name="watcher")
        self.wake = threading.Event()  # set to check right now (after a save, or "check now")
        self.problems = []

    def run(self):
        if not os.path.exists(CONFIG_PATH):
            try:
                write_starter(CONFIG_PATH)
                log("created a starter config at %s" % CONFIG_PATH)
            except OSError as e:
                log("could not create %s: %s" % (CONFIG_PATH, e))
        while True:
            interval = 30
            try:
                cfg, self.problems = read_config()
                if self.problems:
                    log("paused until the config is fixed:\n  " + "\n  ".join(self.problems))
                else:
                    state = load_json(STATE_PATH, {})
                    check(cfg, state)
                    save_state(state)
                    interval = max(60, int(cfg.get("interval_minutes", 15)) * 60)
                    due = next_restart_seconds(state)
                    if due is not None:
                        interval = min(interval, due)
            except Exception as e:  # never let the thread die
                self.problems = ["internal error: %s" % e]
                log("unexpected error: %s" % e)
            self.wake.wait(interval)
            self.wake.clear()


def main():
    once = "--once" in sys.argv
    testing = "--test" in sys.argv
    if once or testing or os.environ.get("TNC_UI", "1") == "0":
        cfg = wait_for_config(wait=not (once or testing))
        if testing:  # send one test message to every channel and exit
            for name in cfg["channels"]:
                notify(cfg, [name], "Companion test", "If you can read this, channel %r works." % name)
            return
        log("watching %d app(s)" % len(cfg["watches"]))
        while True:
            new, problems = read_config()  # config edits apply without a restart
            if problems:  # a bad edit must not stop the watcher: keep the last good config
                log("ignoring config edit, keeping the previous config:\n  " + "\n  ".join(problems))
            else:
                cfg = new
            state = load_json(STATE_PATH, {})
            check(cfg, state)
            save_state(state)
            if once:
                return
            wait = max(60, int(cfg.get("interval_minutes", 15)) * 60)
            due = next_restart_seconds(state)
            time.sleep(wait if due is None else min(wait, due))

    from tnc import icons, web  # imported here so the headless modes need nothing from them

    runner = Runner()
    runner.start()
    icons.Keeper().start()  # does nothing unless TrueNAS's app storage is mounted and icons are set
    web.serve(runner)


if __name__ == "__main__":
    main()
