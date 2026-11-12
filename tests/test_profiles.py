import json
import os
import time
import unittest

from _base import ProfileCase

from claude_profiles import config, sessions


class PersonalCase(ProfileCase):
    def setUp(self):
        super().setUp()
        self.run_cli("init", "--default", "personal")


class AddRemoveTests(PersonalCase):
    def test_add_creates_links_seed_config_and_command(self):
        out, _ = self.run_cli("add", "work")
        pdir = self.home / ".claude-work"
        for item in ("skills", "hooks", "plugins", "projects", "settings.json", "CLAUDE.md"):
            self.assertTrue((pdir / item).is_symlink(), item)
            self.assertEqual(os.path.realpath(pdir / item), os.path.realpath(self.base / item))
        self.assertFalse(os.path.lexists(pdir / "commands"))
        cfg = json.loads((pdir / ".claude.json").read_text())
        self.assertEqual(cfg, {"hasCompletedOnboarding": True, "installMethod": "native",
                               "projects": {"/repo/a": {"hasTrustDialogAccepted": True}}})
        self.assertEqual(os.stat(pdir / ".claude.json").st_mode & 0o777, 0o600)
        profiles = self.config()["profiles"]
        self.assertEqual(profiles["work"], {"config_dir": str(pdir), "color": "magenta"})
        self.assertEqual(os.readlink(self.bin / "work-claude"), str(self.bin / "claude-profile-launch"))
        self.assertIn("work-claude", out)

    def test_never_shares_account_data(self):
        (self.base / ".credentials.json").write_text("{}")
        (self.base / "history.jsonl").write_text("")
        self.run_cli("add", "work")
        pdir = self.home / ".claude-work"
        self.assertFalse(os.path.lexists(pdir / ".credentials.json"))
        self.assertFalse(os.path.lexists(pdir / "history.jsonl"))
        self.assertFalse((pdir / ".claude.json").is_symlink())

    def test_add_validates_name(self):
        self.run_cli("add", "Work", code=1)
        self.run_cli("add", "personal", code=1)
        self.run_cli("add", "1x", code=1)
        self.run_cli("add", "work")
        self.run_cli("add", "work", code=1)
        (self.bin / "other-claude").write_text("#!/bin/sh\n")
        self.run_cli("add", "other", code=1)

    def test_add_rejects_name_clash_on_path(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        clash = elsewhere / "side-claude"
        clash.write_text("#!/bin/sh\n")
        clash.chmod(0o755)
        os.environ["PATH"] = f"{self.bin}:{elsewhere}:/usr/bin:/bin"
        _, err = self.run_cli("add", "side", code=1)
        self.assertIn("already resolves to", err)

    def test_add_without_launcher_writes_nothing(self):
        (self.bin / "claude-profile-launch").unlink()
        self.run_cli("add", "work", code=1)
        self.assertFalse((self.home / ".claude-work").exists())
        self.assertNotIn("work", self.config()["profiles"])

    def test_add_picks_unused_colors(self):
        self.run_cli("add", "work")
        self.run_cli("add", "client", "--color", "blue")
        self.run_cli("add", "side")
        p = self.config()["profiles"]
        self.assertEqual((p["work"]["color"], p["client"]["color"], p["side"]["color"]),
                         ("magenta", "blue", "orange"))

    def test_add_keeps_existing_profile_config(self):
        pdir = self.home / ".claude-work"
        pdir.mkdir()
        (pdir / ".claude.json").write_text('{"oauthAccount": {"emailAddress": "me@work.test"}}')
        self.run_cli("add", "work")
        self.assertIn("me@work.test", (pdir / ".claude.json").read_text())

    def test_remove_keeps_dir_unless_purged(self):
        self.run_cli("add", "work")
        self.run_cli("remove", "work")
        self.assertFalse(os.path.lexists(self.bin / "work-claude"))
        self.assertTrue((self.home / ".claude-work").is_dir())
        self.assertNotIn("work", self.config()["profiles"])
        self.run_cli("add", "work")
        self.run_cli("remove", "work", "--purge", code=1)
        self.assertTrue((self.home / ".claude-work").is_dir())
        self.run_cli("remove", "work", "--purge", "--yes")
        self.assertFalse((self.home / ".claude-work").exists())
        self.assertTrue((self.base / "skills").is_dir())
        self.assertTrue((self.base / "settings.json").is_file())
        self.run_cli("remove", "personal", code=1)
        self.run_cli("remove", "nope", code=1)

    def test_purge_refuses_unexpected_dir(self):
        self.run_cli("add", "work")
        cfg = self.config()
        odd = self.tmp / "odd"
        odd.mkdir()
        cfg["profiles"]["work"]["config_dir"] = str(odd)
        self.config_file.write_text(json.dumps(cfg))
        _, err = self.run_cli("remove", "work", "--purge", "--yes", code=1)
        self.assertIn("refusing", err)
        self.assertTrue(odd.is_dir())
        self.assertIn("work", self.config()["profiles"])

    def test_list(self):
        self.run_cli("add", "work")
        (self.home / ".claude-work" / ".claude.json").write_text('{"oauthAccount": {"emailAddress": "me@work.test"}}')
        out, _ = self.run_cli("list", "--json")
        rows = {r["name"]: r for r in json.loads(out)}
        self.assertEqual(rows["personal"]["email"], "me@personal.test")
        self.assertTrue(rows["personal"]["default"])
        self.assertEqual(rows["work"]["email"], "me@work.test")
        self.assertEqual(rows["work"]["links"], "ok")
        (self.home / ".claude-work" / "skills").unlink()
        out, _ = self.run_cli("list")
        self.assertIn("1 missing", out)


class EnsureTests(PersonalCase):
    def setUp(self):
        super().setUp()
        self.run_cli("add", "work")
        self.pdir = self.home / ".claude-work"
        self.backups = self.state / "backups"

    def test_links_new_shared_items(self):
        (self.base / "commands").mkdir()
        out, _ = self.run_cli("ensure", "work", "--print-dir")
        self.assertEqual(out.strip(), str(self.pdir))
        self.assertTrue((self.pdir / "commands").is_symlink())

    def test_newer_diverged_file_becomes_shared(self):
        link = self.pdir / "settings.json"
        link.unlink()
        link.write_text('{"theme": "light"}')
        later = time.time() + 5
        os.utime(link, (later, later))
        _, err = self.run_cli("ensure", "work")
        self.assertTrue(link.is_symlink())
        self.assertEqual((self.base / "settings.json").read_text(), '{"theme": "light"}')
        self.assertEqual([b.read_text() for b in self.backups.iterdir()], ['{"theme": "dark"}'])
        self.assertIn("now shared", err)

    def test_newer_non_utf8_diverged_file_is_copied_byte_for_byte(self):
        link = self.pdir / "CLAUDE.md"
        link.unlink()
        link.write_bytes(b"\xff\xfe binary \x80")
        later = time.time() + 5
        os.utime(link, (later, later))
        self.run_cli("ensure", "work")
        self.assertTrue(link.is_symlink())
        self.assertEqual((self.base / "CLAUDE.md").read_bytes(), b"\xff\xfe binary \x80")

    def test_older_diverged_file_is_set_aside(self):
        link = self.pdir / "settings.json"
        link.unlink()
        link.write_text('{"theme": "old"}')
        os.utime(link, (1, 1))
        self.run_cli("ensure", "work")
        self.assertTrue(link.is_symlink())
        self.assertEqual((self.base / "settings.json").read_text(), '{"theme": "dark"}')
        self.assertEqual([b.read_text() for b in self.backups.iterdir()], ['{"theme": "old"}'])

    def test_identical_diverged_file_is_relinked_silently(self):
        link = self.pdir / "settings.json"
        link.unlink()
        link.write_text('{"theme": "dark"}')
        _, err = self.run_cli("ensure", "work")
        self.assertTrue(link.is_symlink())
        self.assertEqual(err, "")
        self.assertFalse(self.backups.exists())

    def test_real_directory_is_reported_not_touched(self):
        (self.pdir / "skills").unlink()
        (self.pdir / "skills").mkdir()
        (self.pdir / "skills" / "x.md").write_text("x")
        _, err = self.run_cli("ensure", "work")
        self.assertIn("is a real directory", err)
        self.assertTrue((self.pdir / "skills" / "x.md").exists())

    def test_unknown_profile(self):
        self.run_cli("ensure", "nope", code=2)
        out, _ = self.run_cli("ensure", "personal", "--print-dir")
        self.assertEqual(out, "\n")


class SessionMapTests(PersonalCase):
    def setUp(self):
        super().setUp()
        self.run_cli("add", "work")

    def test_record_hook_and_lookup(self):
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work")
        self.run_cli("record", "--hook", stdin=json.dumps({"session_id": "s-work", "source": "startup"}))
        os.environ.pop("CLAUDE_CONFIG_DIR")
        self.run_cli("record", "s-personal")
        self.assertTrue((self.state / "sessions.jsonl").is_file())
        self.assertEqual(self.run_cli("of", "s-work")[0].strip(), "work")
        self.assertEqual(self.run_cli("of", "s-personal")[0].strip(), "personal")
        self.assertEqual(self.run_cli("of", "s-unknown")[0].strip(), "personal")
        self.assertEqual(self.run_cli("cmd", "s-work")[0].strip(), f"{self.bin / 'work-claude'} --resume s-work")

    def test_record_hook_never_fails(self):
        self.run_cli("record", "--hook", stdin="not json")
        self.run_cli("record", "--hook", stdin="[1, 2]")
        self.config_file.write_text("{broken")
        self.run_cli("record", "--hook", stdin=json.dumps({"session_id": "x"}))

    def test_last_record_wins_and_removed_profile_falls_back(self):
        self.run_cli("record", "s1")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work")
        self.run_cli("record", "s1")
        self.assertEqual(self.run_cli("of", "s1")[0].strip(), "work")
        self.run_cli("remove", "work")
        self.assertEqual(self.run_cli("of", "s1")[0].strip(), "personal")

    def test_cmd_falls_back_to_default_command(self):
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work")
        self.run_cli("record", "s1")
        (self.bin / "work-claude").unlink()
        self.assertEqual(self.run_cli("cmd", "s1")[0].strip(), f"{self.bin / 'personal-claude'} --resume s1")

    def test_compaction(self):
        old = sessions.MAP_COMPACT_AT
        sessions.MAP_COMPACT_AT = 10
        try:
            for i in range(12):
                sessions.record(f"s{i}", "personal")
            sessions.record("s0", "work")
        finally:
            sessions.MAP_COMPACT_AT = old
        self.assertLessEqual(len(sessions.map_path().read_text().splitlines()), 10)
        self.assertEqual(sessions.profile_of(config.load(), "s0"), "work")

    def test_current_and_dir(self):
        self.assertEqual(self.run_cli("current")[0].strip(), "personal")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work") + "/"
        self.assertEqual(self.run_cli("current")[0].strip(), "work")
        self.assertEqual(json.loads(self.run_cli("current", "--json")[0]),
                         {"name": "work", "color": "magenta", "config_dir": str(self.home / ".claude-work")})
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.base)
        self.assertEqual(json.loads(self.run_cli("current", "--json")[0]),
                         {"name": "personal", "color": "green", "config_dir": str(self.base)})
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-ghost")
        self.assertEqual(json.loads(self.run_cli("current", "--json")[0])["name"], "ghost")
        self.assertEqual(self.run_cli("dir", "work")[0].strip(), str(self.home / ".claude-work"))
        self.assertEqual(self.run_cli("dir", "personal")[0], "\n")
        self.run_cli("dir", "nope", code=2)


if __name__ == "__main__":
    unittest.main()
