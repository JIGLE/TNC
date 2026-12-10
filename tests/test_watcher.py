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
    news = True

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/news"):
            body = "[h2]Hi[/h2][img]http://x/i.png[/img]\\n[list][*]New region: the Ashenfall wastes[*]Fixed a crash when [b]crafting[/b] bows[/list] https://x/more"
            items = [{"title": "Update 1.1: Luminance", "url": "http://x/n", "feedname": "steam_community_announcements", "contents": body}]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"appnews": {"newsitems": items if Mock.news else []}}).encode())
            return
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
        Mock.build, Mock.posts, Mock.news = "100", [], True
        os.environ["STEAM_NEWS_API"] = self.url + "/news"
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

    def test_update_adds_latest_patch_notes_when_configured(self):
        self.cfg["watches"][0]["news_app_id"] = 2
        self.run_check()
        Mock.build = "101"
        self.run_check()
        text = Mock.posts[0]["embeds"][0]["description"]
        self.assertTrue(text.startswith("**srv has updated.**\n[Update 1.1: Luminance](http://x/n)\n"))
        self.assertIn("> New region: the Ashenfall wastes\n> Fixed a crash when crafting bows\n", text)
        self.assertNotIn("[", text.split("\n", 2)[2])
        self.assertTrue(text.endswith("-# Server build 100 \u2192 101"))

    def test_custom_message_without_notes_placeholder_gets_notes_appended(self):
        self.cfg["watches"][0]["news_app_id"] = 2
        self.cfg["watches"][0]["message"] = "{app}: {old} -> {new}"
        self.run_check()
        Mock.build = "101"
        self.run_check()
        text = Mock.posts[0]["embeds"][0]["description"]
        self.assertTrue(text.startswith("srv: 100 -> 101\n[Update 1.1: Luminance]"))

    def _manifest(self, build):
        path = os.path.join(self.tmp.name if hasattr(self, "tmp") else tempfile.gettempdir(), "appmanifest_1.acf")
        with open(path, "w") as f:
            f.write('"AppState"\n{\n\t"appid"\t\t"1"\n\t"buildid"\t\t"%s"\n}\n' % build)
        return path

    def test_running_build_reads_appmanifest(self):
        path = self._manifest("98765")
        self.assertEqual(watcher.running_build({"manifest_path": path}), "98765")
        self.assertIsNone(watcher.running_build({"manifest_path": path + ".missing"}))
        self.assertIsNone(watcher.running_build({}))

    def test_update_message_shows_running_build_then_confirms_apply(self):
        path = self._manifest("100")
        self.cfg["watches"][0]["manifest_path"] = path
        self.run_check()
        Mock.build = "101"
        self.run_check()
        self.assertTrue(Mock.posts[0]["embeds"][0]["description"].endswith("100 \u2192 101 \u00b7 running build 100 (restart to update)"))
        self.run_check()
        self.assertEqual(len(Mock.posts), 1)  # still old build: no follow-up
        self._manifest("101")
        self.run_check()
        self.assertEqual(len(Mock.posts), 2)
        self.assertEqual(Mock.posts[1]["embeds"][0]["title"], "srv: now running the latest build")
        self.run_check()
        self.assertEqual(len(Mock.posts), 2)  # only once

    def test_clean_notes_strips_markup_and_limits(self):
        lines = watcher.clean_notes("[b]Hi[/b]\n[url=http://a]A very long patch line " + "word " * 60 + "[/url]\nsecond real line here\nthird real line here")
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].endswith("...") and len(lines[0]) <= 143)
        self.assertEqual(lines[1], "second real line here")

    def test_no_news_or_no_news_app_leaves_message_alone(self):
        for news_app, has_news in ((None, True), (2, False)):
            Mock.posts, Mock.news, Mock.build = [], has_news, "100"
            self.state = {}
            self.cfg["watches"][0].pop("news_app_id", None)
            if news_app:
                self.cfg["watches"][0]["news_app_id"] = news_app
            self.run_check()
            Mock.build = "101"
            self.run_check()
            text = Mock.posts[0]["embeds"][0]["description"]
            self.assertEqual(text, "**srv has updated.**\n-# Server build 100 \u2192 101")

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


class FirstRunTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "sub", "config.json")
        self.old = watcher.CONFIG_PATH, watcher.log, os.environ.get("DISCORD_WEBHOOK_URL")
        watcher.CONFIG_PATH = self.path
        watcher.log = lambda m: None
        os.environ.pop("DISCORD_WEBHOOK_URL", None)

    def tearDown(self):
        watcher.CONFIG_PATH, watcher.log = self.old[0], self.old[1]
        if self.old[2] is None:
            os.environ.pop("DISCORD_WEBHOOK_URL", None)
        else:
            os.environ["DISCORD_WEBHOOK_URL"] = self.old[2]
        self.dir.cleanup()

    def test_missing_config_gets_a_starter_and_waits_for_a_real_webhook(self):
        waits = []

        def fix_it(seconds):  # the user edits the file while we wait
            waits.append(seconds)
            with open(self.path) as f:
                cfg = json.load(f)
            cfg["channels"]["discord"]["webhook_url"] = "https://example.com/hook"
            with open(self.path, "w") as f:
                json.dump(cfg, f)

        cfg = watcher.wait_for_config(wait=True, sleep=fix_it, retry_seconds=7)
        self.assertEqual(waits, [7])
        self.assertEqual(cfg["channels"]["discord"]["webhook_url"], "https://example.com/hook")
        self.assertEqual(cfg["watches"][0]["app_id"], 4019830)

    def test_webhook_from_environment_makes_the_starter_ready_immediately(self):
        os.environ["DISCORD_WEBHOOK_URL"] = "https://example.com/from-env"
        cfg = watcher.wait_for_config(wait=True, sleep=lambda s: self.fail("should not wait"))
        self.assertEqual(cfg["channels"]["discord"]["webhook_url"], "https://example.com/from-env")
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o600")

    def test_environment_webhook_overrides_the_file_but_a_placeholder_does_not(self):
        os.makedirs(os.path.dirname(self.path))
        cfg = watcher.starter_config()
        cfg["channels"]["discord"]["webhook_url"] = "https://example.com/in-file"
        with open(self.path, "w") as f:
            json.dump(cfg, f)
        os.environ["DISCORD_WEBHOOK_URL"] = watcher.PLACEHOLDER
        self.assertEqual(watcher.read_config()[0]["channels"]["discord"]["webhook_url"], "https://example.com/in-file")
        os.environ["DISCORD_WEBHOOK_URL"] = "https://example.com/from-env"
        got, problems = watcher.read_config()
        self.assertEqual(got["channels"]["discord"]["webhook_url"], "https://example.com/from-env")
        self.assertEqual(problems, [])

    def test_existing_config_is_never_overwritten(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{not json")
        calls = []

        def repair(seconds):
            calls.append(seconds)
            with open(self.path, "w") as f:
                json.dump(watcher.starter_config() | {"channels": {"d": {"type": "ntfy", "topic": "t"}}, "watches": []}, f)

        cfg = watcher.wait_for_config(wait=True, sleep=repair)
        self.assertEqual(len(calls), 1)  # waited on the broken file instead of replacing it
        self.assertIn("d", cfg["channels"])

    def test_one_shot_modes_exit_instead_of_waiting(self):
        with self.assertRaises(SystemExit) as cm:
            watcher.wait_for_config(wait=False)
        self.assertIn("placeholder", str(cm.exception))

    def test_validate_reports_missing_keys_and_placeholders(self):
        cfg = {"channels": {"d": {"type": "discord", "webhook_url": watcher.PLACEHOLDER},
                            "t": {"type": "telegram", "bot_token": "x"}},
               "watches": [{"name": "w", "source": "steam", "channels": ["d"]}]}
        problems = " ".join(watcher.validate(cfg))
        self.assertIn("placeholder", problems)
        self.assertIn("'chat_id'", problems)
        self.assertIn("'app_id'", problems)


if __name__ == "__main__":
    unittest.main()
