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
import time
import urllib.error
import urllib.parse
import urllib.request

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


CHANNELS = {"discord": send_discord, "telegram": send_telegram, "ntfy": send_ntfy, "webhook": send_webhook}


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
def render(template, w, old, new):
    return (template.replace("{app}", w["name"]).replace("{old}", str(old)).replace("{new}", str(new)))


def check(cfg, state):
    default_tpl = cfg.get("message", "{app} was updated from {old} to {new}.")
    fail_after = int(cfg.get("alert_after_failures", 3))
    for w in cfg["watches"]:
        if not w.get("enabled", True):
            continue
        name = w["name"]
        st = state.setdefault(name, {"value": None, "failures": 0, "alerted": False})
        try:
            value = SOURCES[w["source"]](w)
        except Exception as e:
            st["failures"] += 1
            log("%s: check failed (%d): %s" % (name, st["failures"], e))
            if st["failures"] >= fail_after and not st["alerted"]:
                st["alerted"] = True
                notify(cfg, w["channels"], "%s: update check is failing" % name,
                       "The %s check has failed %d times in a row: %s" % (w["source"], st["failures"], e))
            continue
        if st["alerted"]:
            notify(cfg, w["channels"], "%s: update check recovered" % name, "The check works again.")
        st["failures"], st["alerted"] = 0, False
        old = st["value"]
        if old is None:
            st["value"] = value
            log("%s: baseline %s" % (name, value))
            if cfg.get("notify_on_first_run", False):
                notify(cfg, w["channels"], "%s is being watched" % name, "Current: %s" % value)
        elif value != old:
            log("%s: %s -> %s" % (name, old, value))
            sent = notify(cfg, w["channels"], "%s updated" % name, render(w.get("message", default_tpl), w, old, value))
            if sent or not w["channels"]:
                st["value"] = value
            else:
                log("%s: no channel accepted the message, will retry next check" % name)
        else:
            log("%s: unchanged (%s)" % (name, value))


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
CHANNEL_REQUIRED = {"discord": ["webhook_url"], "telegram": ["bot_token", "chat_id"], "ntfy": ["topic"], "webhook": ["url"]}
SOURCE_REQUIRED = {"steam": ["app_id"], "image": ["image"], "github": ["repo"]}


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
        "message": "{app} was updated from build {old} to {new}. Expect a short downtime while it restarts.",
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


def main():
    once = "--once" in sys.argv
    testing = "--test" in sys.argv
    cfg = wait_for_config(wait=not (once or testing))
    if testing:  # send one test message to every channel and exit
        for name in cfg["channels"]:
            notify(cfg, [name], "Companion test", "If you can read this, channel %r works." % name)
        return
    log("watching %d app(s) every %d min" % (len(cfg["watches"]), max(1, int(cfg.get("interval_minutes", 15)))))
    while True:
        new, problems = read_config()  # config edits apply without a restart
        if problems:  # a bad edit must not stop the watcher: keep the last good config
            log("ignoring config edit, keeping the previous config:\n  " + "\n  ".join(problems))
        else:
            cfg = new
        interval = max(60, int(cfg.get("interval_minutes", 15)) * 60)
        state = load_json(STATE_PATH, {})
        check(cfg, state)
        save_state(state)
        if once:
            return
        time.sleep(interval)


if __name__ == "__main__":
    main()
