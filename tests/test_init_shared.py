import json
import os
import unittest

from _base import ProfileCase


class InitTests(ProfileCase):
    def test_init_defaults(self):
        self.run_cli("init")
        cfg = self.config()
        self.assertEqual(cfg["version"], 1)
        self.assertEqual(cfg["default_profile"], "default")
        self.assertEqual(cfg["base_dir"], str(self.base))
        self.assertEqual(cfg["profiles"], {"default": {"color": "green", "config_dir": str(self.base)}})
        self.assertEqual(cfg["shared"], {"extra": [], "exclude": []})
        self.assertTrue((self.bin / "default-claude").is_symlink())

    def test_init_is_idempotent_and_renames_default(self):
        self.run_cli("init", "--default", "personal")
        first = self.config_file.read_text()
        self.run_cli("init", "--default", "personal")
        self.assertEqual(self.config_file.read_text(), first)
        self.run_cli("add", "work")
        self.run_cli("init", "--default", "me")
        cfg = self.config()
        self.assertEqual(cfg["default_profile"], "me")
        self.assertNotIn("personal", cfg["profiles"])
        self.assertEqual(cfg["profiles"]["me"]["config_dir"], str(self.base))
        self.assertIn("work", cfg["profiles"])
        self.assertFalse(os.path.lexists(self.bin / "personal-claude"))
        self.assertTrue((self.bin / "me-claude").is_symlink())
        self.run_cli("init", "--default", "work", code=1)
        self.run_cli("init", "--default", "Bad", code=1)

    def test_init_refuses_foreign_command(self):
        (self.bin / "personal-claude").write_text("#!/bin/sh\n")
        self.run_cli("init", "--default", "personal", code=1)
        self.assertFalse(self.config_file.exists())

    def test_add_without_init_runs_it(self):
        self.run_cli("add", "work")
        cfg = self.config()
        self.assertEqual(cfg["default_profile"], "default")
        self.assertTrue((self.bin / "default-claude").is_symlink())
        self.assertTrue((self.bin / "work-claude").is_symlink())
        self.run_cli("add", "default", code=1)

    def link_bins_into(self, d):
        d.mkdir(parents=True, exist_ok=True)
        for name in ("claude-profile", "claude-profile-launch"):
            (d / name).symlink_to(self.bin / name)

    def test_init_with_default_bin_dir_removes_recorded_one(self):
        custom = self.tmp / "custom"
        self.link_bins_into(custom)
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(custom)
        self.run_cli("init")
        self.assertEqual(self.config()["bin_dir"], str(custom))
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(self.bin)
        self.run_cli("init")
        self.assertNotIn("bin_dir", self.config())

    def test_init_makes_relative_bin_dir_absolute(self):
        self.link_bins_into(self.tmp / "relbin")
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = "relbin"
        old = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, old)
        self.run_cli("init")
        self.assertEqual(self.config()["bin_dir"], os.path.abspath("relbin"))

    def test_missing_config_behaves_as_default(self):
        out, _ = self.run_cli("list", "--json")
        rows = json.loads(out)
        self.assertEqual([r["name"] for r in rows], ["default"])
        self.assertEqual(self.run_cli("current")[0].strip(), "default")
        self.assertFalse(self.config_file.exists())

    def test_custom_base_dir_is_exported(self):
        other = self.home / "claude-base"
        (other / "skills").mkdir(parents=True)
        self.run_cli("init", "--default", "main", "--base-dir", str(other))
        self.assertEqual(self.run_cli("dir", "main")[0].strip(), str(other))
        self.run_cli("add", "work")
        self.assertEqual(os.path.realpath(self.home / ".claude-work" / "skills"), os.path.realpath(other / "skills"))

    def test_config_env_override(self):
        custom = self.tmp / "custom.json"
        os.environ["CLAUDE_PROFILES_CONFIG"] = str(custom)
        self.run_cli("init", "--default", "personal")
        self.assertTrue(custom.is_file())
        self.assertFalse(self.config_file.exists())


class SharedTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        self.pdir = self.home / ".claude-work"

    def test_removing_settings_json_warns(self):
        self.run_cli("init", "--default", "personal")
        _, err = self.run_cli("shared", "remove", "settings.json")
        self.assertIn("SessionStart hook", err)
        self.assertIn("settings.json", self.config()["shared"]["exclude"])

    def test_init_records_custom_bin_dir_and_cli_reads_it(self):
        custom = self.tmp / "cbin"
        custom.mkdir()
        for name in ("claude-profile", "claude-profile-launch"):
            (custom / name).symlink_to(self.bin / name)
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(custom)
        self.run_cli("init", "--default", "personal")
        self.assertEqual(self.config()["bin_dir"], str(custom))
        del os.environ["CLAUDE_PROFILE_BIN_DIR"]
        self.run_cli("add", "side")
        self.assertTrue((custom / "side-claude").is_symlink())

    def test_list(self):
        out, _ = self.run_cli("shared", "list")
        self.assertIn("settings.json  [default]", out)
        self.assertIn("agents  [default] (missing in base dir)", out)

    def test_add_extra_item_links_everywhere(self):
        (self.base / "foo").mkdir()
        (self.base / "foo" / "a.txt").write_text("a")
        self.run_cli("shared", "add", "foo")
        self.assertEqual(self.config()["shared"]["extra"], ["foo"])
        self.assertTrue((self.pdir / "foo").is_symlink())
        out, _ = self.run_cli("shared", "add", "foo")
        self.assertIn("already shared", out)
        self.assertEqual(self.config()["shared"]["extra"], ["foo"])

    def test_add_missing_item_links_later(self):
        out, _ = self.run_cli("shared", "add", "bar")
        self.assertIn("does not exist yet", out)
        self.assertFalse(os.path.lexists(self.pdir / "bar"))
        (self.base / "bar").write_text("x")
        self.run_cli("ensure", "work")
        self.assertTrue((self.pdir / "bar").is_symlink())

    def test_refuses_account_data(self):
        for item in (".claude.json", ".credentials.json", "history.jsonl", "sessions", "../x", "a/b"):
            self.run_cli("shared", "add", item, code=1)
        self.assertEqual(self.config()["shared"]["extra"], [])

    def test_remove_turns_link_into_copy(self):
        (self.base / "skills" / "s.md").write_text("skill")
        self.run_cli("shared", "remove", "skills")
        self.assertEqual(self.config()["shared"]["exclude"], ["skills"])
        self.assertFalse((self.pdir / "skills").is_symlink())
        self.assertEqual((self.pdir / "skills" / "s.md").read_text(), "skill")
        self.assertEqual((self.base / "skills" / "s.md").read_text(), "skill")
        self.run_cli("ensure", "work")
        self.assertFalse((self.pdir / "skills").is_symlink())
        self.run_cli("shared", "remove", "skills", code=1)
        self.run_cli("shared", "remove", "settings.json")
        self.assertEqual((self.pdir / "settings.json").read_text(), '{"theme": "dark"}')
        self.assertFalse((self.pdir / "settings.json").is_symlink())

    def test_remove_extra_and_readd_default(self):
        (self.base / "foo").write_text("f")
        self.run_cli("shared", "add", "foo")
        self.run_cli("shared", "remove", "foo")
        self.assertEqual(self.config()["shared"], {"extra": [], "exclude": []})
        self.assertEqual((self.pdir / "foo").read_text(), "f")
        self.run_cli("shared", "remove", "hooks")
        (self.pdir / "hooks").rename(self.pdir / "hooks.mine")
        self.run_cli("shared", "add", "hooks")
        self.assertEqual(self.config()["shared"]["exclude"], [])
        self.assertTrue((self.pdir / "hooks").is_symlink())


if __name__ == "__main__":
    unittest.main()
