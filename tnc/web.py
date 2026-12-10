"""The Companion web UI: a login, a small JSON API, and three static files.

Standard library only. Secrets (webhook URLs, tokens, passwords) are never sent to
the browser: they come back masked, and a masked value in a save means "keep it".
"""
import copy
import hmac
import http.cookies
import json
import os
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tnc import icons, truenas, watcher

MASK = "********"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/app.js": ("app.js", "application/javascript; charset=utf-8"),
         "/app.css": ("app.css", "text/css; charset=utf-8")}
SESSION_SECONDS = 30 * 24 * 3600
MAX_BODY = 256 * 1024


# ------------------------------------------------------------------ config
def secret_keys(kind):
    return {f["key"] for f in watcher.CHANNEL_SCHEMA[kind]["fields"] if f["secret"]}


def mask_config(cfg):
    out = copy.deepcopy(cfg)
    for ch in out.get("channels", {}).values():
        for key in secret_keys(ch.get("type")) if ch.get("type") in watcher.CHANNEL_SCHEMA else ():
            if ch.get(key):
                ch[key] = MASK
    t = out.get("truenas")
    if t and t.get("api_key"):
        t["api_key"] = MASK
    return out


def _int(value, name, low, high):
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a whole number" % name)
    if not low <= n <= high:
        raise ValueError("%s must be between %d and %d" % (name, low, high))
    return n


def clean_config(new, old):
    """Build a config from what the browser sent. Raises ValueError with all problems."""
    if not isinstance(new, dict):
        raise ValueError("config must be an object")
    old = old or {}
    problems = []
    out = {
        "interval_minutes": _int(new.get("interval_minutes", 15), "check interval", 1, 1440),
        "alert_after_failures": _int(new.get("alert_after_failures", 3), "alert after failures", 1, 100),
        "notify_on_first_run": bool(new.get("notify_on_first_run", False)),
        "message": str(new.get("message") or "")[:1000],
        "channels": {}, "watches": [],
    }
    for name, ch in (new.get("channels") or {}).items():
        kind = ch.get("type") if isinstance(ch, dict) else None
        if not NAME_RE.match(str(name)):
            problems.append("channel name %r: use letters, digits, - or _ (max 40)" % name)
            continue
        if kind not in watcher.CHANNEL_SCHEMA:
            problems.append("channel %r has unknown type %r" % (name, kind))
            continue
        prev = (old.get("channels") or {}).get(name) or {}
        built = dict(prev) if prev.get("type") == kind else {"type": kind}
        for f in watcher.CHANNEL_SCHEMA[kind]["fields"]:
            key, value = f["key"], ch.get(f["key"])
            if f["secret"] and value == MASK:
                continue  # keep what is saved
            if value is None or value == "":
                built.pop(key, None)
            elif f["kind"] == "int":
                try:
                    built[key] = _int(value, "%s of channel %r" % (f["label"], name), 1, 65535)
                except ValueError as e:
                    problems.append(str(e))
            else:
                built[key] = str(value).strip()
        out["channels"][name] = built
    for w in new.get("watches") or []:
        if not isinstance(w, dict):
            problems.append("each watch must be an object")
            continue
        if not NAME_RE.match(str(w.get("name", ""))):
            problems.append("watch name %r: use letters, digits, - or _ (max 40)" % w.get("name"))
            continue
        kind = w.get("source")
        built = {"name": w["name"], "source": kind, "enabled": bool(w.get("enabled", True)),
                 "channels": [str(c) for c in (w.get("channels") or [])]}
        if kind in watcher.SOURCE_SCHEMA:
            f = watcher.SOURCE_SCHEMA[kind]["field"]
            value = w.get(f["key"])
            if f["kind"] == "int" and value not in (None, ""):
                try:
                    value = _int(value, f["label"], 1, 2**31)
                except ValueError as e:
                    problems.append(str(e))
                    value = None
            if value not in (None, ""):
                built[f["key"]] = value if f["kind"] == "int" else str(value).strip()
        if w.get("message"):
            built["message"] = str(w["message"])[:1000]
        if kind == "steam" and w.get("restart_app"):
            built["restart_app"] = str(w["restart_app"]).strip()[:100]
            try:
                built["restart_delay_minutes"] = _int(w.get("restart_delay_minutes", 15), "restart delay", 0, 1440)
            except ValueError as e:
                problems.append(str(e))
        if kind == "steam" and w.get("manifest_path"):
            built["manifest_path"] = str(w["manifest_path"]).strip()[:300]
        if kind == "steam" and w.get("news_app_id") not in (None, ""):
            built["news_app_id"] = str(w["news_app_id"]).strip()[:20]
        out["watches"].append(built)
    nt = new.get("truenas") if isinstance(new.get("truenas"), dict) else {}
    ot = old.get("truenas") if isinstance(old.get("truenas"), dict) else {}
    url = str(nt.get("url") or "").strip()[:200]
    key = ot.get("api_key", "") if nt.get("api_key") == MASK else str(nt.get("api_key") or "").strip()[:500]
    if url and not re.match(r"^(https?|wss?)://", url):
        problems.append("TrueNAS address must start with http:// or https://")
    if url or key:
        out["truenas"] = {"url": url, "verify_tls": bool(nt.get("verify_tls", False))}
        if key:
            out["truenas"]["api_key"] = key
    names = [w["name"] for w in out["watches"]]
    if len(names) != len(set(names)):
        problems.append("two watches have the same name")
    problems += watcher.validate(out)
    if problems:
        raise ValueError("\n".join(dict.fromkeys(problems)))
    return out


def scrub(text, ch):
    """Remove a channel's secrets from an error message before showing it."""
    for key in secret_keys(ch.get("type")):
        if ch.get(key):
            text = text.replace(str(ch[key]), "***")
    return text


# -------------------------------------------------------------------- auth
class Auth:
    def __init__(self):
        self.password, self.source = self._load_password()
        self.sessions = {}
        self.failures = 0

    @staticmethod
    def _load_password():
        pw = os.environ.get("TNC_PASSWORD", "").strip()
        if pw and pw != watcher.PLACEHOLDER:
            return pw, "TNC_PASSWORD"
        path = os.path.join(os.path.dirname(watcher.CONFIG_PATH) or ".", "auth.json")
        try:
            with open(path) as f:
                return json.load(f)["password"], path
        except (FileNotFoundError, KeyError, ValueError):
            pass
        pw = secrets.token_urlsafe(9)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"password": pw}, f)
        return pw, path

    def login(self, attempt, sleep=time.sleep):
        if hmac.compare_digest(str(attempt).encode(), self.password.encode()):
            self.failures = 0
            token = secrets.token_urlsafe(32)
            self.sessions[token] = time.time() + SESSION_SECONDS
            return token
        self.failures += 1
        sleep(min(1 + self.failures, 8))  # slows down password guessing
        return None

    def valid(self, token):
        exp = self.sessions.get(token)
        if exp and exp > time.time():
            return True
        self.sessions.pop(token, None)
        return False


# --------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    server_version = "tnc"

    def log_message(self, *args):
        pass

    # helpers
    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src https: http: data:; "
                         "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj, extra=None):
        self._send(code, json.dumps(obj).encode(), "application/json", extra)

    def _token(self):
        c = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return c["tnc_session"].value if "tnc_session" in c else None

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def _guard(self, write):
        """Returns True if the request may continue."""
        if write and self.headers.get("X-TNC") != "1":  # blocks cross-site form posts
            self._json(403, {"error": "missing X-TNC header"})
            return False
        if self.path.split("?")[0] == "/api/login":
            return True
        if not self.server.auth.valid(self._token()):
            self._json(401, {"error": "login required"})
            return False
        return True

    # routes
    def do_GET(self):
        path = self.path.split("?")[0]
        if path in FILES:
            name, ctype = FILES[path]
            with open(os.path.join(UI_DIR, name), "rb") as f:
                return self._send(200, f.read(), ctype)
        if not path.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        if not self._guard(False):
            return
        if path == "/api/schema":
            return self._json(200, {"channels": watcher.CHANNEL_SCHEMA, "sources": watcher.SOURCE_SCHEMA, "mask": MASK})
        if path == "/api/config":
            cfg, _ = watcher.read_config()
            return self._json(200, mask_config(cfg or watcher.starter_config()))
        if path == "/api/status":
            return self._json(200, self.server.status())
        if path == "/api/icons":
            if not icons.available():
                return self._json(200, {"available": False, "path": icons.IX_PATH, "apps": []})
            return self._json(200, {"available": True, "path": icons.IX_PATH, "apps": icons.list_apps()})
        self._json(404, {"error": "not found"})

    def _write(self, method):
        path = self.path.split("?")[0]
        if not path.startswith("/api/"):
            return self._json(404, {"error": "not found"})
        if not self._guard(True):
            return
        try:
            body = self._body()
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        srv = self.server
        if path == "/api/login" and method == "POST":
            token = srv.auth.login(body.get("password", ""))
            if not token:
                return self._json(401, {"error": "wrong password"})
            cookie = "tnc_session=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d" % (token, SESSION_SECONDS)
            return self._json(200, {"ok": True}, {"Set-Cookie": cookie})
        if path == "/api/logout" and method == "POST":
            srv.auth.sessions.pop(self._token(), None)
            return self._json(200, {"ok": True}, {"Set-Cookie": "tnc_session=; Path=/; Max-Age=0"})
        if path == "/api/config" and method == "PUT":
            old, _ = watcher.read_config()
            try:
                cfg = clean_config(body, old)
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            watcher.save_config(cfg)
            srv.runner.wake.set()  # check straight away, so a new watch gets its baseline
            return self._json(200, {"ok": True})
        if path == "/api/test-channel" and method == "POST":
            cfg, _ = watcher.read_config()
            ch = ((cfg or {}).get("channels") or {}).get(body.get("name"))
            if not ch:
                return self._json(404, {"error": "save the channel first, then test it"})
            try:
                watcher.CHANNELS[ch["type"]](ch, "Companion test", "If you can read this, this channel works.")
            except Exception as e:
                return self._json(200, {"ok": False, "error": scrub(str(e), ch)})
            return self._json(200, {"ok": True})
        if path == "/api/test-truenas" and method == "POST":
            cfg, _ = watcher.read_config()
            app = str(body.get("app") or "").strip()
            try:
                if app:
                    return self._json(200, {"ok": True, "message": "App %r is %s." % (app, truenas.app_state(cfg or {}, app))})
                with truenas.Client(cfg or {}):
                    pass
                return self._json(200, {"ok": True, "message": "Connected and logged in."})
            except Exception as e:
                return self._json(200, {"ok": False, "error": str(e)})
        if path == "/api/icons/find" and method == "POST":
            page = str(body.get("url") or "").strip()
            if not icons.URL_RE.match(page):
                return self._json(400, {"error": "enter the address you open the app at, starting with http:// or https://"})
            return self._json(200, icons.find_page_icons(page))
        if path == "/api/icons" and method == "PUT":
            if not icons.available():
                return self._json(400, {"error": "TrueNAS app storage is not mounted into this app (see the Icons page)"})
            try:
                changed = icons.set_wanted(str(body.get("name", "")), str(body.get("icon") or "").strip())
            except (OSError, ValueError) as e:
                return self._json(400, {"error": str(e)})
            return self._json(200, {"ok": True, "changed": changed})
        if path == "/api/check-now" and method == "POST":
            srv.runner.wake.set()
            return self._json(200, {"ok": True})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        self._write("POST")

    def do_PUT(self):
        self._write("PUT")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, runner, auth=None):
        super().__init__(addr, Handler)
        self.runner = runner
        self.auth = auth or Auth()

    def status(self):
        cfg, _ = watcher.read_config()
        state = watcher.load_json(watcher.STATE_PATH, {})
        watches = []
        for w in (cfg or {}).get("watches", []):
            st = state.get(w["name"], {})
            watches.append({"name": w["name"], "enabled": w.get("enabled", True), "value": st.get("value"),
                            "failures": st.get("failures", 0), "last_check": st.get("last_check"),
                            "last_error": st.get("last_error"), "last_change": st.get("last_change"),
                            "running": watcher.running_build(w) if w.get("manifest_path") else None})
        return {"problems": self.runner.problems, "watches": watches, "events": state.get("_events", []),
                "env_override": bool(os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
                                     and os.environ.get("DISCORD_WEBHOOK_URL", "").strip() != watcher.PLACEHOLDER),
                "now": int(time.time())}


def serve(runner):
    port = int(os.environ.get("TNC_PORT", "8787"))
    auth = Auth()
    srv = Server(("0.0.0.0", port), runner, auth)
    watcher.log("UI on port %d. Password: %s (from %s)" % (port, auth.password if auth.source != "TNC_PASSWORD" else "(your TNC_PASSWORD)", auth.source))
    srv.serve_forever()
