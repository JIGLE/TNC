import http.client
import json
import os
import socketserver
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from tnc import icons, watcher, web


class FakeRunner:
    def __init__(self):
        self.wake = threading.Event()
        self.problems = []


class Hook(BaseHTTPRequestHandler):
    posts = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        Hook.posts.append((self.path, json.loads(self.rfile.read(int(self.headers["content-length"])))))
        self.send_response(204)
        self.end_headers()


class FakeSMTP(socketserver.StreamRequestHandler):
    """Just enough SMTP to receive one message."""
    mails = []

    def handle(self):
        w = lambda s: self.wfile.write((s + "\r\n").encode())
        w("220 fake")
        data, in_data = [], False
        for raw in self.rfile:
            line = raw.decode().rstrip("\r\n")
            if in_data:
                if line == ".":
                    in_data = False
                    FakeSMTP.mails.append("\n".join(data))
                    w("250 ok")
                else:
                    data.append(line)
            elif line.upper().startswith(("EHLO", "HELO")):
                w("250 fake")
            elif line.upper().startswith(("MAIL", "RCPT")):
                w("250 ok")
            elif line.upper() == "DATA":
                in_data = True
                w("354 go")
            elif line.upper() == "QUIT":
                w("221 bye")
                return
            else:
                w("250 ok")


def serve(handler, server_cls=HTTPServer):
    srv = server_cls(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class WebTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hook = serve(Hook)
        cls.hook_url = "http://127.0.0.1:%d/hook" % cls.hook.server_port

    @classmethod
    def tearDownClass(cls):
        cls.hook.shutdown()

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.saved = (watcher.CONFIG_PATH, watcher.STATE_PATH, watcher.log, os.environ.get("TNC_PASSWORD"),
                      os.environ.get("DISCORD_WEBHOOK_URL"))
        watcher.CONFIG_PATH = os.path.join(self.dir.name, "config.json")
        watcher.STATE_PATH = os.path.join(self.dir.name, "state.json")
        watcher.log = lambda m: None
        os.environ["TNC_PASSWORD"] = "hunter2"
        os.environ.pop("DISCORD_WEBHOOK_URL", None)
        Hook.posts = []
        cfg = watcher.starter_config()
        cfg["channels"]["discord"]["webhook_url"] = self.hook_url
        watcher.save_config(cfg)
        self.runner = FakeRunner()
        auth = web.Auth()
        auth.login = lambda attempt, _a=auth: web.Auth.login(_a, attempt, sleep=lambda s: None)
        self.srv = web.Server(("127.0.0.1", 0), self.runner, auth)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.cookie = None

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        (watcher.CONFIG_PATH, watcher.STATE_PATH, watcher.log) = self.saved[:3]
        for key, old in (("TNC_PASSWORD", self.saved[3]), ("DISCORD_WEBHOOK_URL", self.saved[4])):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        self.dir.cleanup()

    def call(self, method, path, body=None, header=True, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if header:
            headers["X-TNC"] = "1"
        if cookie and self.cookie:
            headers["Cookie"] = self.cookie
        c.request(method, path, json.dumps(body) if body is not None else None, headers)
        r = c.getresponse()
        raw = r.read()
        c.close()
        if r.getheader("Set-Cookie") and "Max-Age=0" not in r.getheader("Set-Cookie"):
            self.cookie = r.getheader("Set-Cookie").split(";")[0]
        try:
            return r.status, json.loads(raw), r
        except ValueError:
            return r.status, raw, r

    def login(self):
        self.assertEqual(self.call("POST", "/api/login", {"password": "hunter2"})[0], 200)

    # ---- access control
    def test_api_needs_a_login_but_the_page_does_not(self):
        self.assertEqual(self.call("GET", "/api/config")[0], 401)
        status, body, resp = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("default-src 'none'", resp.getheader("Content-Security-Policy"))

    def test_writes_need_the_csrf_header(self):
        self.assertEqual(self.call("POST", "/api/login", {"password": "hunter2"}, header=False)[0], 403)

    def test_wrong_password_is_refused(self):
        self.assertEqual(self.call("POST", "/api/login", {"password": "nope"})[0], 401)
        self.assertIsNone(self.cookie)

    def test_session_cookie_is_httponly_and_samesite(self):
        _, _, resp = self.call("POST", "/api/login", {"password": "hunter2"})
        cookie = resp.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)

    def test_logout_ends_the_session(self):
        self.login()
        self.call("POST", "/api/logout", {})
        self.assertEqual(self.call("GET", "/api/config")[0], 401)

    # ---- config
    def test_secrets_are_masked_and_kept_on_save(self):
        self.login()
        _, cfg, _ = self.call("GET", "/api/config")
        self.assertEqual(cfg["channels"]["discord"]["webhook_url"], web.MASK)
        self.assertNotIn(self.hook_url, json.dumps(cfg))
        cfg["channels"]["discord"]["username"] = "Renamed"
        self.assertEqual(self.call("PUT", "/api/config", cfg)[0], 200)
        saved = watcher.load_json(watcher.CONFIG_PATH, None)
        self.assertEqual(saved["channels"]["discord"]["webhook_url"], self.hook_url)  # kept, not the mask
        self.assertEqual(saved["channels"]["discord"]["username"], "Renamed")
        self.assertTrue(self.runner.wake.is_set())
        self.assertEqual(oct(os.stat(watcher.CONFIG_PATH).st_mode & 0o777), "0o600")

    def test_add_a_channel_and_a_watch_from_the_ui(self):
        self.login()
        _, cfg, _ = self.call("GET", "/api/config")
        cfg["channels"]["phone"] = {"type": "ntfy", "topic": "homelab", "server": "https://ntfy.sh"}
        cfg["watches"].append({"name": "valheim", "source": "image", "image": "lloesche/valheim-server:latest",
                               "channels": ["phone", "discord"], "enabled": True, "message": ""})
        self.assertEqual(self.call("PUT", "/api/config", cfg)[0], 200)
        saved = watcher.load_json(watcher.CONFIG_PATH, None)
        self.assertEqual(saved["channels"]["phone"]["topic"], "homelab")
        self.assertEqual(saved["watches"][1]["image"], "lloesche/valheim-server:latest")
        self.assertNotIn("message", saved["watches"][1])  # an empty message means "use the default"

    def test_invalid_config_is_rejected_and_the_file_is_untouched(self):
        self.login()
        with open(watcher.CONFIG_PATH) as f:
            before = f.read()
        _, cfg, _ = self.call("GET", "/api/config")
        cfg["watches"][0]["channels"] = ["ghost"]
        cfg["channels"]["bad name!"] = {"type": "discord", "webhook_url": "x"}
        status, body, _ = self.call("PUT", "/api/config", cfg)
        self.assertEqual(status, 400)
        self.assertIn("ghost", body["error"])
        self.assertIn("bad name", body["error"])
        with open(watcher.CONFIG_PATH) as f:
            self.assertEqual(f.read(), before)

    def test_missing_required_fields_are_reported(self):
        self.login()
        _, cfg, _ = self.call("GET", "/api/config")
        cfg["channels"]["mail"] = {"type": "email", "host": "smtp.example.com"}
        status, body, _ = self.call("PUT", "/api/config", cfg)
        self.assertEqual(status, 400)
        self.assertIn("'from'", body["error"])
        self.assertIn("'to'", body["error"])

    def test_the_starter_config_is_shown_even_while_it_is_incomplete(self):
        watcher.save_config(watcher.starter_config())  # still has the placeholder webhook
        self.login()
        status, cfg, _ = self.call("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(cfg["watches"][0]["name"], "dragonwilds-server")

    # ---- actions and status
    def test_send_test_message_through_a_saved_channel(self):
        self.login()
        status, body, _ = self.call("POST", "/api/test-channel", {"name": "discord"})
        self.assertEqual(body, {"ok": True})
        self.assertEqual(Hook.posts[0][1]["embeds"][0]["title"], "Companion test")
        self.assertEqual(self.call("POST", "/api/test-channel", {"name": "nope"})[0], 404)

    def test_a_failed_test_reports_the_error_without_leaking_secrets(self):
        ch = {"type": "telegram", "bot_token": "SECRET-TOKEN", "chat_id": "1"}
        self.assertEqual(web.scrub("bad url https://x/botSECRET-TOKEN/send", ch), "bad url https://x/bot***/send")

    def test_status_lists_watches_events_and_problems(self):
        self.login()
        self.runner.problems = ["something is wrong"]
        watcher.save_state({"dragonwilds-server": {"value": "5", "failures": 0, "last_check": 1},
                            "_events": [{"ts": 1, "watch": "dragonwilds-server", "kind": "baseline", "text": "x", "delivered": 0}]})
        _, st, _ = self.call("GET", "/api/status")
        self.assertEqual(st["problems"], ["something is wrong"])
        self.assertEqual(st["watches"][0]["value"], "5")
        self.assertEqual(len(st["events"]), 1)

    def test_check_now_wakes_the_runner(self):
        self.login()
        self.call("POST", "/api/check-now", {})
        self.assertTrue(self.runner.wake.is_set())

    def test_password_is_generated_once_and_reused(self):
        os.environ.pop("TNC_PASSWORD")
        first = web.Auth().password
        self.assertEqual(web.Auth().password, first)
        self.assertEqual(oct(os.stat(os.path.join(self.dir.name, "auth.json")).st_mode & 0o777), "0o600")

    # ---- icons
    def with_ix(self):
        ix = os.path.join(self.dir.name, "ix")
        os.makedirs(os.path.join(ix, "app_configs", "companion"))
        with open(os.path.join(ix, "app_configs", "companion", "metadata.yaml"), "w") as f:
            f.write("custom_app: true\nhuman_version: 1\nmetadata:\n  title: Custom App\n  version: 1.0.0\nversion: 1.0.0\n")
        old = icons.IX_PATH
        icons.IX_PATH = ix
        self.addCleanup(setattr, icons, "IX_PATH", old)
        return ix

    def test_icons_page_explains_a_missing_mount(self):
        self.login()
        icons.IX_PATH = os.path.join(self.dir.name, "nowhere")
        status, body, _ = self.call("GET", "/api/icons")
        self.assertEqual((status, body["available"]), (200, False))
        self.assertEqual(self.call("PUT", "/api/icons", {"name": "companion", "icon": "https://x.test/a.png"})[0], 400)

    def test_icons_can_be_set_listed_and_removed(self):
        ix = self.with_ix()
        self.login()
        status, body, _ = self.call("PUT", "/api/icons", {"name": "companion", "icon": "https://x.test/a.png"})
        self.assertEqual((status, body["ok"]), (200, True))
        with open(os.path.join(ix, "app_configs", "companion", "metadata.yaml")) as f:
            self.assertIn("  icon: 'https://x.test/a.png'\n", f.read())
        apps = self.call("GET", "/api/icons")[1]["apps"]
        self.assertEqual([(a["name"], a["icon"], a["applied"]) for a in apps], [("companion", "https://x.test/a.png", True)])
        self.assertEqual(self.call("PUT", "/api/icons", {"name": "companion", "icon": ""})[0], 200)
        self.assertIsNone(self.call("GET", "/api/icons")[1]["apps"][0]["icon"])

    def test_icons_reject_bad_input_and_need_the_csrf_header(self):
        self.with_ix()
        self.login()
        for bad in ({"name": "companion", "icon": "file:///etc/passwd"}, {"name": "../x", "icon": "https://x.test/a.png"},
                    {"name": "missing", "icon": "https://x.test/a.png"}):
            self.assertEqual(self.call("PUT", "/api/icons", bad)[0], 400)
        self.assertEqual(self.call("PUT", "/api/icons", {"name": "companion", "icon": "https://x.test/a.png"}, header=False)[0], 403)

    def test_icon_finder_and_embedded_icons_through_the_api(self):
        ix = self.with_ix()
        self.login()
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

        class Page(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = {"/": b'<link rel="icon" href="/i.png">', "/i.png": png}.get(self.path)
                self.send_response(200 if body else 404)
                self.end_headers()
                self.wfile.write(body or b"")

        page = serve(Page)
        try:
            status, found, _ = self.call("POST", "/api/icons/find", {"url": "http://127.0.0.1:%d/" % page.server_port})
        finally:
            page.shutdown()
        self.assertEqual(status, 200)
        data = found["candidates"][0]["data"]
        self.assertTrue(data.startswith("data:image/png;base64,"))
        self.assertEqual(self.call("PUT", "/api/icons", {"name": "companion", "icon": data})[0], 200)
        with open(os.path.join(ix, "app_configs", "companion", "metadata.yaml")) as f:
            self.assertIn("  icon: '" + data + "'\n", f.read())
        self.assertEqual(self.call("POST", "/api/icons/find", {"url": "file:///etc/passwd"})[0], 400)
        self.assertEqual(self.call("PUT", "/api/icons", {"name": "companion", "icon": "data:text/html;base64,PGI+"})[0], 400)
        self.assertEqual(self.call("POST", "/api/icons/find", {"url": "http://127.0.0.1:1/"}, header=False)[0], 403)
        self.assertIn("img-src https: http: data:", self.call("GET", "/")[2].getheader("Content-Security-Policy"))

    def test_page_allows_icon_previews_but_still_no_scripts_from_elsewhere(self):
        csp = self.call("GET", "/")[2].getheader("Content-Security-Policy")
        self.assertIn("img-src https: http: data:", csp)
        self.assertIn("script-src 'self'", csp)


class ChannelTest(unittest.TestCase):
    def test_slack_posts_text(self):
        srv = serve(Hook)
        Hook.posts = []
        watcher.send_slack({"webhook_url": "http://127.0.0.1:%d/s" % srv.server_port}, "T", "body")
        srv.shutdown()
        self.assertEqual(Hook.posts[0][1], {"text": "*T*\nbody"})

    def test_email_is_delivered_over_smtp(self):
        srv = serve(FakeSMTP, socketserver.TCPServer)
        FakeSMTP.mails = []
        watcher.send_email({"host": "127.0.0.1", "port": srv.server_address[1], "security": "none",
                            "from": "nas@example.com", "to": "me@example.com"}, "Subject here", "Hello body")
        srv.shutdown()
        self.assertIn("Subject: Subject here", FakeSMTP.mails[0])
        self.assertIn("Hello body", FakeSMTP.mails[0])

    def test_check_records_an_activity_log(self):
        srv = serve(Hook)
        Hook.posts = []
        watcher.log = lambda m: None
        cfg = {"channels": {"d": {"type": "discord", "webhook_url": "http://127.0.0.1:%d/h" % srv.server_port}},
               "watches": [{"name": "w", "source": "steam", "app_id": 1, "channels": ["d"]}]}
        builds = iter(["1", "2"])
        watcher.SOURCES["steam"], real = (lambda w: next(builds)), watcher.SOURCES["steam"]
        try:
            state = {}
            watcher.check(cfg, state)
            watcher.check(cfg, state)
        finally:
            watcher.SOURCES["steam"] = real
            srv.shutdown()
        kinds = [e["kind"] for e in state["_events"]]
        self.assertEqual(kinds, ["update", "baseline"])  # newest first
        self.assertEqual(state["_events"][0]["delivered"], 1)
        self.assertEqual(state["w"]["last_change"]["new"], "2")
        self.assertIsNone(state["w"]["last_error"])


if __name__ == "__main__":
    unittest.main()
