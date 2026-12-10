import json
import os
import socket
import struct
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from tnc import truenas, watcher


class FakeTrueNAS(threading.Thread):
    """Speaks just enough websocket + JSON-RPC to log in and accept a few calls."""

    def __init__(self, key="K", fail_redeploy=False):
        super().__init__(daemon=True)
        self.key, self.fail_redeploy, self.calls = key, fail_redeploy, []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.url = "http://127.0.0.1:%d" % self.sock.getsockname()[1]
        self.start()

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    @staticmethod
    def read(conn, n):
        data = b""
        while len(data) < n:
            chunk = conn.recv(n - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def reply(self, conn, obj):
        body = json.dumps(obj).encode()
        conn.sendall(bytes([0x81, len(body)]) + body if len(body) < 126 else bytes([0x81, 126]) + struct.pack(">H", len(body)) + body)

    def serve(self, conn):
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                head += conn.recv(1024)
            self.path = head.split(b" ")[1].decode()
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
            while True:
                b1, b2 = self.read(conn, 2)
                n = b2 & 0x7F
                if n == 126:
                    n = struct.unpack(">H", self.read(conn, 2))[0]
                mask = self.read(conn, 4)
                msg = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(self.read(conn, n))))
                self.calls.append((msg["method"], msg["params"]))
                if msg["method"] == "auth.login_with_api_key":
                    self.reply(conn, {"jsonrpc": "2.0", "id": msg["id"], "result": msg["params"][0] == self.key})
                elif msg["method"] == "app.redeploy" and self.fail_redeploy:
                    self.reply(conn, {"jsonrpc": "2.0", "id": msg["id"], "error": {"message": "nope", "data": {"reason": "app is locked"}}})
                elif msg["method"] == "app.query":
                    self.reply(conn, {"jsonrpc": "2.0", "id": msg["id"], "result": [{"name": "dw", "state": "RUNNING"}]})
                else:
                    self.reply(conn, {"jsonrpc": "2.0", "id": msg["id"], "result": 1})
        except (EOFError, OSError):
            pass
        finally:
            conn.close()


class Hook(BaseHTTPRequestHandler):
    posts = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        Hook.posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(204)
        self.end_headers()


class RestartTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Hook)
        cls.hook = "http://127.0.0.1:%d/hook" % cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        watcher.log = lambda m: None

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Hook.posts = []
        self.tmp = tempfile.TemporaryDirectory()
        watcher.STATE_PATH = os.path.join(self.tmp.name, "state.json")
        self.tn = FakeTrueNAS()
        self.cfg = {"truenas": {"url": self.tn.url, "api_key": "K"},
                    "channels": {"d": {"type": "discord", "webhook_url": self.hook}},
                    "watches": [{"name": "srv", "source": "steam", "app_id": 1, "channels": ["d"],
                                 "restart_app": "dw", "restart_delay_minutes": 15}]}
        self.state = {"srv": {"value": "100"}}
        os.environ.pop("TRUENAS_URL", None)
        os.environ.pop("TRUENAS_API_KEY", None)

    def tearDown(self):
        self.tmp.cleanup()
        self.tn.sock.close()

    def restarts(self):
        return [c for c in self.tn.calls if c[0] == "app.redeploy"]

    def test_client_logs_in_and_redeploys(self):
        truenas.restart_app(self.cfg, "dw")
        self.assertEqual(self.tn.calls, [("auth.login_with_api_key", ["K"]), ("app.redeploy", ["dw"])])
        self.assertEqual(truenas.app_state(self.cfg, "dw"), "RUNNING")

    def test_wrong_key_is_reported_without_leaking_it(self):
        self.cfg["truenas"]["api_key"] = "WRONG"
        with self.assertRaises(truenas.TrueNASError) as cm:
            truenas.restart_app(self.cfg, "dw")
        self.assertNotIn("WRONG", str(cm.exception))
        self.assertEqual(self.restarts(), [])

    def test_restart_waits_for_the_delay_then_happens_once(self):
        w = self.cfg["watches"][0]
        note = watcher.schedule_restart(self.cfg, w, self.state["srv"], "101", now=1000)
        self.assertIn("in 15 minutes", note)
        watcher.process_restarts(self.cfg, self.state, now=1000 + 14 * 60)
        self.assertEqual(self.restarts(), [])
        watcher.process_restarts(self.cfg, self.state, now=1000 + 15 * 60)
        self.assertEqual(self.restarts(), [("app.redeploy", ["dw"])])
        self.assertEqual(Hook.posts[-1]["embeds"][0]["title"], "srv: restarting")
        watcher.schedule_restart(self.cfg, w, self.state["srv"], "101", now=5000)  # same build again
        watcher.process_restarts(self.cfg, self.state, now=9999)
        self.assertEqual(len(self.restarts()), 1)  # never twice for one build

    def test_no_restart_when_already_running_the_build(self):
        manifest = os.path.join(self.tmp.name, "a.acf")
        with open(manifest, "w") as f:
            f.write('"buildid"\t"101"')
        w = self.cfg["watches"][0]
        w["manifest_path"] = manifest
        watcher.schedule_restart(self.cfg, w, self.state["srv"], "101", now=0)
        watcher.process_restarts(self.cfg, self.state, now=99999)
        self.assertEqual(self.restarts(), [])

    def test_failed_restart_alerts_and_does_not_retry(self):
        self.tn.fail_redeploy = True
        w = self.cfg["watches"][0]
        watcher.schedule_restart(self.cfg, w, self.state["srv"], "101", now=0)
        watcher.process_restarts(self.cfg, self.state, now=99999)
        self.assertEqual(Hook.posts[-1]["embeds"][0]["title"], "srv: restart failed")
        self.assertIn("app is locked", Hook.posts[-1]["embeds"][0]["description"])
        watcher.process_restarts(self.cfg, self.state, now=999999)
        self.assertEqual(len(self.restarts()), 1)

    def test_nothing_scheduled_without_truenas_or_restart_app(self):
        w = self.cfg["watches"][0]
        self.assertEqual(watcher.schedule_restart({}, w, self.state["srv"], "101"), "")
        self.assertNotIn("restart_due", self.state["srv"])
        self.assertEqual(watcher.schedule_restart(self.cfg, {"name": "x"}, self.state["srv"], "101"), "")

    def test_next_restart_seconds(self):
        self.assertIsNone(watcher.next_restart_seconds(self.state, now=0))
        self.state["srv"]["restart_due"] = {"build": "1", "at": 600}
        self.assertEqual(watcher.next_restart_seconds(self.state, now=100), 500)


if __name__ == "__main__":
    unittest.main()


class WebConfigTest(unittest.TestCase):
    def test_api_key_is_masked_kept_and_restart_fields_saved(self):
        from tnc import web
        old = {"truenas": {"url": "https://nas", "api_key": "SECRET"}}
        new = {"truenas": {"url": "https://nas", "api_key": web.MASK},
               "watches": [{"name": "srv", "source": "steam", "app_id": 1, "channels": [],
                            "restart_app": "dw", "restart_delay_minutes": "20"}]}
        out = web.clean_config(new, old)
        self.assertEqual(out["truenas"]["api_key"], "SECRET")
        self.assertEqual(web.mask_config(out)["truenas"]["api_key"], web.MASK)
        self.assertEqual((out["watches"][0]["restart_app"], out["watches"][0]["restart_delay_minutes"]), ("dw", 20))
        with self.assertRaises(ValueError):
            web.clean_config({"truenas": {"url": "nas.local", "api_key": "k"}}, {})
