import os
import stat
import tempfile
import unittest

from tnc import icons, watcher

# The shapes below are copied from a real TrueNAS SCALE system.
COMPANION = """custom_app: true
human_version: 1.0.0_custom
metadata:
  app_version: custom
  capabilities: []
  description: This is a custom app where user can use his/her own docker compose
    file for deploying services
  home: ''
  host_mounts: []
  maintainers: []
  name: custom-app
  run_as_context: []
  sources: []
  title: Custom App
  train: stable
  version: 1.0.0
migrated: false
notes: null
portals: {}
version: 1.0.0
"""

MEALIE = """custom_app: false
human_version: v3.32.0_1.9.26
metadata:
  annotations:
    min_scale_version: 24.10.2.2
  app_version: v3.32.0
  categories:
  - productivity
  home: https://docs.mealie.io/
  icon: https://media.sys.truenas.net/apps/mealie/icons/icon.png
  keywords:
  - recipes
  name: mealie
  title: Mealie
  train: community
  version: 1.9.26
migrated: false
notes: null
portals: {}
version: 1.9.26
"""


def combined(*apps):
    out = []
    for name, text in apps:
        out.append(name + ":")
        out.extend(("  " + l) if l else l for l in text.rstrip("\n").split("\n"))
    return "\n".join(out) + "\n"


class TextEditTest(unittest.TestCase):
    def test_adds_one_line_and_nothing_else(self):
        new = icons.set_icon(COMPANION, ["metadata"], "https://x.test/a.png")
        old_lines, new_lines = COMPANION.split("\n"), new.split("\n")
        self.assertEqual(len(new_lines), len(old_lines) + 1)
        self.assertEqual([l for l in new_lines if l not in old_lines], ["  icon: 'https://x.test/a.png'"])
        self.assertEqual(icons.get_icon(new, ["metadata"]), "https://x.test/a.png")

    def test_replaces_an_existing_icon_and_removes_it(self):
        new = icons.set_icon(MEALIE, ["metadata"], "https://x.test/b.png")
        self.assertEqual(new.count("icon:"), 1)
        self.assertEqual(icons.get_icon(new, ["metadata"]), "https://x.test/b.png")
        self.assertEqual(icons.set_icon(new, ["metadata"], None), MEALIE.replace(
            "  icon: https://media.sys.truenas.net/apps/mealie/icons/icon.png\n", ""))

    def test_is_idempotent(self):
        once = icons.set_icon(COMPANION, ["metadata"], "https://x.test/a.png")
        self.assertEqual(icons.set_icon(once, ["metadata"], "https://x.test/a.png"), once)

    def test_reads_plain_and_quoted_values(self):
        self.assertEqual(icons.get_icon(MEALIE, ["metadata"]), "https://media.sys.truenas.net/apps/mealie/icons/icon.png")
        self.assertIsNone(icons.get_icon(COMPANION, ["metadata"]))

    def test_combined_file_edits_only_the_named_app(self):
        text = combined(("companion", COMPANION), ("mealie", MEALIE), ("zed", COMPANION))
        new = icons.set_icon(text, ["companion", "metadata"], "https://x.test/a.png")
        self.assertEqual(icons.get_icon(new, ["companion", "metadata"]), "https://x.test/a.png")
        self.assertEqual(icons.get_icon(new, ["mealie", "metadata"]), "https://media.sys.truenas.net/apps/mealie/icons/icon.png")
        self.assertIsNone(icons.get_icon(new, ["zed", "metadata"]))
        self.assertEqual(new.count("icon:"), 2)
        self.assertIn("    icon: 'https://x.test/a.png'\n    app_version: custom", new)

    def test_a_missing_app_is_an_error_not_a_guess(self):
        with self.assertRaises(KeyError):
            icons.set_icon(combined(("mealie", MEALIE)), ["companion", "metadata"], "https://x.test/a.png")

    def test_an_icon_elsewhere_in_the_file_is_not_touched(self):
        text = COMPANION + "other:\n  metadata:\n    icon: keep\n"
        new = icons.set_icon(text, ["metadata"], "https://x.test/a.png")
        self.assertIn("    icon: keep", new)

    def test_quotes_in_a_url_are_escaped(self):
        new = icons.set_icon(COMPANION, ["metadata"], "https://x.test/it's.png")
        self.assertEqual(icons.get_icon(new, ["metadata"]), "https://x.test/it's.png")


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ix = os.path.join(self.tmp.name, "ix")
        data = os.path.join(self.tmp.name, "data")
        os.makedirs(data)
        self.old = watcher.CONFIG_PATH
        watcher.CONFIG_PATH = os.path.join(data, "config.json")
        for name, text in (("companion", COMPANION), ("mealie", MEALIE)):
            os.makedirs(os.path.join(self.ix, "app_configs", name))
            with open(icons.per_app_path(name, self.ix), "w") as f:
                f.write(text)
        with open(icons.combined_path(self.ix), "w") as f:
            f.write(combined(("companion", COMPANION), ("mealie", MEALIE)))
        os.chmod(icons.combined_path(self.ix), 0o600)

    def tearDown(self):
        watcher.CONFIG_PATH = self.old
        self.tmp.cleanup()

    def shown(self, name):
        return icons.current(name, self.ix)

    def test_apply_updates_both_files_and_keeps_a_backup(self):
        changed = icons.apply("companion", "https://x.test/a.png", self.ix)
        self.assertEqual(sorted(changed), ["all", "app"])
        self.assertEqual(self.shown("companion"), ("https://x.test/a.png",) * 2)
        self.assertEqual(sorted(os.listdir(icons.backup_dir())) and len(os.listdir(icons.backup_dir())), 2)
        self.assertEqual(stat.S_IMODE(os.stat(icons.combined_path(self.ix)).st_mode), 0o600)
        self.assertEqual([n for n in os.listdir(self.ix) if "tmp" in n], [])

    def test_applying_the_same_icon_changes_nothing(self):
        icons.apply("companion", "https://x.test/a.png", self.ix)
        before = len(os.listdir(icons.backup_dir()))
        self.assertEqual(icons.apply("companion", "https://x.test/a.png", self.ix), [])
        self.assertEqual(len(os.listdir(icons.backup_dir())), before)

    def test_rejects_bad_input(self):
        for name, url in (("companion", "javascript:alert(1)"), ("companion", "https://x.test/a b.png"),
                          ("../etc", "https://x.test/a.png"), ("nope", "https://x.test/a.png")):
            with self.assertRaises(ValueError):
                icons.apply(name, url, self.ix)

    def test_backups_are_pruned(self):
        for i in range(icons.KEEP_BACKUPS + 5):
            icons.apply("companion", "https://x.test/%d.png" % i, self.ix)
        names = [n for n in os.listdir(icons.backup_dir()) if n.startswith("companion-")]
        self.assertEqual(len(names), icons.KEEP_BACKUPS)

    def test_icon_comes_back_after_truenas_rewrites_the_files(self):
        icons.set_wanted("companion", "https://x.test/a.png", self.ix)
        self.assertEqual(icons.reapply(self.ix), [])  # nothing to fix while it is in place
        with open(icons.per_app_path("companion", self.ix), "w") as f:  # a reinstall
            f.write(COMPANION)
        with open(icons.combined_path(self.ix), "w") as f:
            f.write(combined(("companion", COMPANION), ("mealie", MEALIE)))
        self.assertEqual(icons.reapply(self.ix), ["companion"])
        self.assertEqual(self.shown("companion"), ("https://x.test/a.png",) * 2)

    def test_icon_is_restored_in_the_combined_file_alone(self):
        icons.set_wanted("companion", "https://x.test/a.png", self.ix)
        with open(icons.combined_path(self.ix), "w") as f:  # TrueNAS rebuilt it from a stale copy
            f.write(combined(("companion", COMPANION), ("mealie", MEALIE)))
        self.assertEqual(icons.reapply(self.ix), ["companion"])

    def test_an_app_that_is_gone_is_skipped_and_remembered(self):
        icons.set_wanted("companion", "https://x.test/a.png", self.ix)
        os.remove(icons.per_app_path("companion", self.ix))
        self.assertEqual(icons.reapply(self.ix), [])
        self.assertIn("companion", icons.load_wanted())

    def test_removing_a_custom_icon_takes_the_line_out_but_a_catalog_icon_stays(self):
        icons.set_wanted("companion", "https://x.test/a.png", self.ix)
        icons.set_wanted("companion", "", self.ix)
        self.assertEqual(self.shown("companion"), (None, None))
        self.assertEqual(icons.load_wanted(), {})
        icons.set_wanted("mealie", "https://x.test/m.png", self.ix)
        icons.set_wanted("mealie", "", self.ix)
        self.assertEqual(self.shown("mealie")[0], "https://x.test/m.png")  # TrueNAS restores its own on update

    def test_list_apps_reports_state(self):
        icons.set_wanted("companion", "https://x.test/a.png", self.ix)
        apps = {a["name"]: a for a in icons.list_apps(self.ix)}
        self.assertTrue(apps["companion"]["custom"])
        self.assertTrue(apps["companion"]["applied"])
        self.assertEqual(apps["companion"]["title"], "Custom App")
        self.assertFalse(apps["mealie"]["custom"])
        self.assertEqual(apps["mealie"]["title"], "Mealie")
        self.assertIsNone(apps["mealie"]["wanted"])
        self.assertEqual(apps["mealie"]["icon"], "https://media.sys.truenas.net/apps/mealie/icons/icon.png")


if __name__ == "__main__":
    unittest.main()
