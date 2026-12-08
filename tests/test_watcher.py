import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from tnc import watcher


class Mock(BaseHTTPRequestHandler):
    """Pretends to be both the Steam info API (GET) and a Discord webhook (POST)."""

    build = "100"
    posts = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        if Mock.build == "FAIL":
            self.send_response(500)
            self.end_headers()
            return
        body = {"status": "success", "data": {"1": {"depots": {"branches": {"public": {"buildid": Mock.build}}}}}}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        n = int(self.headers.get("content-length", 0))
        Mock.posts.append(json.loads(self.rfile.read(n)))
        self.send_response(204)
        self.end_headers()


class WatcherTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Mock)
        cls.url = "http://127.0.0.1:%d" % cls.srv.server_port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["STEAM_API"] = cls.url

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Mock.build, Mock.posts = "100", []
        self.state = {}
        self.cfg = {
            "alert_after_failures": 2,
            "channels": {
                "ok": {"type": "discord", "webhook_url": self.url + "/hook"},
                "dead": {"type": "webhook", "url": "http://127.0.0.1:1/x"},
            },
            "watches": [{"name": "srv", "source": "steam", "app_id": 1, "channels": ["ok"]}],
        }

    def run_check(self):
        watcher.log = lambda m: None
        watcher.check(self.cfg, self.state)

    def titles(self):
        return [p["embeds"][0]["title"] for p in Mock.posts]

    def test_first_run_is_a_silent_baseline(self):
        self.run_check()
        self.assertEqual(self.state["srv"]["value"], "100")
        self.assertEqual(Mock.posts, [])

    def test_unchanged_sends_nothing(self):
        self.run_check()
        self.run_check()
        self.assertEqual(Mock.posts, [])

    def test_update_notifies_with_old_and_new(self):
        self.run_check()
        Mock.build = "101"
        self.run_check()
        self.assertEqual(self.titles(), ["srv updated"])
        self.assertIn("100", Mock.posts[0]["embeds"][0]["description"])
        self.assertIn("101", Mock.posts[0]["embeds"][0]["description"])
        self.assertEqual(self.state["srv"]["value"], "101")

    def test_dead_channel_does_not_block_others(self):
        self.cfg["watches"][0]["channels"] = ["dead", "ok"]
        self.run_check()
        Mock.build = "101"
        self.run_check()
        self.assertEqual(self.titles(), ["srv updated"])

    def test_update_is_retried_when_every_channel_is_down(self):
        self.cfg["watches"][0]["channels"] = ["dead"]
        self.run_check()
        Mock.build = "101"
        self.run_check()
        self.assertEqual(self.state["srv"]["value"], "100")  # not advanced, so it retries
        self.cfg["watches"][0]["channels"] = ["ok"]
        self.run_check()
        self.assertEqual(self.titles(), ["srv updated"])
        self.assertEqual(self.state["srv"]["value"], "101")

    def test_repeated_failures_alert_once_then_report_recovery(self):
        self.run_check()
        Mock.build = "FAIL"
        for _ in range(4):
            self.run_check()
        self.assertEqual(self.titles(), ["srv: update check is failing"])
        Mock.build = "100"
        self.run_check()
        self.assertEqual(self.titles(), ["srv: update check is failing", "srv: update check recovered"])
        self.assertEqual(self.state["srv"]["failures"], 0)

    def test_per_watch_message_template(self):
        self.cfg["watches"][0]["message"] = "{app}: {old} -> {new}"
        self.run_check()
        Mock.build = "101"
        self.run_check()
        self.assertEqual(Mock.posts[0]["embeds"][0]["description"], "srv: 100 -> 101")

    def test_disabled_watch_is_skipped(self):
        self.cfg["watches"][0]["enabled"] = False
        self.run_check()
        self.assertEqual(self.state, {})

    def test_validate_catches_config_mistakes(self):
        bad = {"channels": {"a": {"type": "carrier-pigeon"}},
               "watches": [{"name": "x", "source": "rss", "channels": ["nope"]}]}
        self.assertEqual(len(watcher.validate(bad)), 3)
        self.assertEqual(watcher.validate(self.cfg), [])

    def test_split_image(self):
        s = watcher._split_image
        self.assertEqual(s("python"), ("docker.io", "library/python", "latest"))
        self.assertEqual(s("lloesche/valheim-server:3"), ("docker.io", "lloesche/valheim-server", "3"))
        self.assertEqual(s("ghcr.io/jigle/tnc:main"), ("ghcr.io", "jigle/tnc", "main"))
        self.assertEqual(s("docker.io/library/nginx"), ("docker.io", "library/nginx", "latest"))

    def test_state_is_saved_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            watcher.STATE_PATH = os.path.join(d, "state.json")
            watcher.save_state({"a": {"value": "1"}})
            self.assertEqual(watcher.load_json(watcher.STATE_PATH, None), {"a": {"value": "1"}})
            self.assertEqual(os.listdir(d), ["state.json"])


if __name__ == "__main__":
    unittest.main()
