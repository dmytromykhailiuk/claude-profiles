import json
import os
import sys
import unittest

from _base import ROOT, ProfileCase


class SetupTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.run_cli("init", "--default", "personal")
        self.hook_cmd = f"{self.bin / 'claude-profile'} record --hook"
        self.sl_cmd = f"{self.bin / 'claude-profile'} statusline full"
        (self.base / "settings.json").write_text(json.dumps({
            "theme": "dark",
            "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "mine"}]}],
                      "Stop": [{"hooks": [{"type": "command", "command": "stop"}]}]}}))

    def our_hooks(self, settings):
        return [h for e in settings.get("hooks", {}).get("SessionStart", []) for h in e["hooks"]
                if h["command"] == self.hook_cmd]

    def test_setup_is_idempotent_and_keeps_other_keys(self):
        self.run_cli("setup", "--statusline", "full")
        first = (self.base / "settings.json").read_text()
        self.run_cli("setup", "--statusline", "full")
        self.assertEqual((self.base / "settings.json").read_text(), first)
        s = self.settings()
        self.assertEqual(s["theme"], "dark")
        self.assertEqual(len(self.our_hooks(s)), 1)
        entry = next(e for e in s["hooks"]["SessionStart"] if self.our_hooks({"hooks": {"SessionStart": [e]}}))
        self.assertEqual(entry["matcher"], "startup|resume|clear|compact")
        self.assertEqual(s["hooks"]["SessionStart"][0]["hooks"][0]["command"], "mine")
        self.assertIn("Stop", s["hooks"])
        self.assertEqual(s["statusLine"], {"type": "command", "command": self.sl_cmd, "padding": 0,
                                           "refreshInterval": 15})
        self.assertEqual(json.loads((self.base / "settings.json.bak").read_text())["theme"], "dark")
        self.assertNotIn("statusLine", json.loads((self.base / "settings.json.bak").read_text()))
        installed = json.loads((self.state / "installed.json").read_text())
        self.assertEqual(installed["hook_command"], self.hook_cmd)
        self.assertEqual(installed["statusline"]["command"], self.sl_cmd)

    def test_existing_legacy_hook_is_not_duplicated_and_statusline_untouched(self):
        legacy_hook = "bash ~/.claude/profiles/hooks/claude-profile-session.sh"
        dashboard = {"type": "command", "command": "node ~/.claude/statusline/dashboard.js"}
        s = self.settings()
        s["hooks"]["SessionStart"].append({"hooks": [{"type": "command", "command": legacy_hook}]})
        s["statusLine"] = dashboard
        (self.base / "settings.json").write_text(json.dumps(s))
        self.run_cli("setup")
        after = self.settings()
        commands = [h["command"] for e in after["hooks"]["SessionStart"] for h in e["hooks"]]
        self.assertEqual(commands, ["mine", legacy_hook])
        self.assertEqual(after["statusLine"], dashboard)
        self.assertNotIn("hook_command", json.loads((self.state / "installed.json").read_text()))
        self.run_cli("setup", "--uninstall")
        self.assertEqual(self.settings(), s)

    def test_paths_with_spaces_are_quoted_and_legacy_entries_recognized(self):
        spaced = self.tmp / "my bin"
        spaced.mkdir()
        (spaced / "claude-profile").symlink_to(self.bin / "claude-profile")
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(spaced)
        quoted = f"'{spaced / 'claude-profile'}'"
        self.run_cli("setup", "--statusline", "full")
        s = self.settings()
        self.assertEqual(s["statusLine"]["command"], f"{quoted} statusline full")
        self.assertTrue(any(h["command"] == f"{quoted} record --hook"
                            for e in s["hooks"]["SessionStart"] for h in e["hooks"]))
        first = (self.base / "settings.json").read_text()
        self.run_cli("setup", "--statusline", "full")
        self.assertEqual((self.base / "settings.json").read_text(), first)
        legacy = f"{spaced / 'claude-profile'} statusline full"
        s["statusLine"]["command"] = legacy
        (self.base / "settings.json").write_text(json.dumps(s))
        self.run_cli("setup", "--uninstall")
        self.assertNotIn("statusLine", self.settings())

    def test_plain_setup_requotes_legacy_statusline(self):
        spaced = self.tmp / "my bin"
        spaced.mkdir()
        (spaced / "claude-profile").symlink_to(self.bin / "claude-profile")
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(spaced)
        self.run_cli("setup", "--statusline", "tag")
        s = self.settings()
        s["statusLine"]["command"] = f"{spaced / 'claude-profile'} statusline tag"
        (self.base / "settings.json").write_text(json.dumps(s))
        self.run_cli("setup")
        self.assertEqual(self.settings()["statusLine"]["command"], f"'{spaced / 'claude-profile'}' statusline tag")

    def test_setup_switches_statusline_mode_and_none(self):
        self.run_cli("setup", "--statusline", "full")
        self.run_cli("setup", "--statusline", "tag")
        self.assertTrue(self.settings()["statusLine"]["command"].endswith("statusline tag"))
        self.assertEqual(self.settings()["statusLine"]["refreshInterval"], 60)
        self.run_cli("setup")
        self.assertTrue(self.settings()["statusLine"]["command"].endswith("statusline tag"))
        self.run_cli("setup", "--statusline", "none")
        self.assertNotIn("statusLine", self.settings())
        self.assertEqual(len(self.our_hooks(self.settings())), 1)

    def test_foreign_statusline_needs_force_and_is_restored(self):
        s = self.settings()
        s["statusLine"] = {"type": "command", "command": "other"}
        (self.base / "settings.json").write_text(json.dumps(s))
        _, err = self.run_cli("setup", "--statusline", "full", code=1)
        self.assertIn("--force", err)
        self.assertEqual(self.settings()["statusLine"]["command"], "other")
        self.assertEqual(self.our_hooks(self.settings()), [])
        self.run_cli("setup", "--statusline", "full", "--force")
        self.assertEqual(self.settings()["statusLine"]["command"], self.sl_cmd)
        self.run_cli("setup", "--uninstall")
        s = self.settings()
        self.assertEqual(s["statusLine"], {"type": "command", "command": "other"})
        self.assertEqual(self.our_hooks(s), [])

    def test_setup_without_statusline_leaves_foreign_one(self):
        s = self.settings()
        s["statusLine"] = {"type": "command", "command": "other"}
        (self.base / "settings.json").write_text(json.dumps(s))
        self.run_cli("setup")
        self.assertEqual(self.settings()["statusLine"]["command"], "other")
        self.assertEqual(len(self.our_hooks(self.settings())), 1)

    def test_dry_run_writes_nothing(self):
        before = (self.base / "settings.json").read_text()
        out, _ = self.run_cli("setup", "--statusline", "full", "--dry-run")
        self.assertIn("would write", out)
        self.assertEqual((self.base / "settings.json").read_text(), before)
        self.assertFalse((self.state / "installed.json").exists())
        self.assertFalse((self.base / "settings.json.bak").exists())

    def test_uninstall_removes_only_ours(self):
        self.run_cli("setup", "--statusline", "tag")
        self.run_cli("setup", "--uninstall")
        s = self.settings()
        self.assertEqual(s["hooks"]["SessionStart"], [{"matcher": "startup",
                                                       "hooks": [{"type": "command", "command": "mine"}]}])
        self.assertNotIn("statusLine", s)
        self.assertFalse((self.state / "installed.json").exists())

    def test_uninstall_drops_empty_hooks(self):
        (self.base / "settings.json").write_text('{"theme": "dark"}')
        self.run_cli("setup")
        self.run_cli("setup", "--uninstall")
        self.assertEqual(self.settings(), {"theme": "dark"})

    def test_setup_writes_through_symlinked_settings(self):
        real = self.tmp / "dotfiles-settings.json"
        real.write_text('{"theme": "dark"}')
        (self.base / "settings.json").unlink()
        (self.base / "settings.json").symlink_to(real)
        self.run_cli("setup")
        self.assertTrue((self.base / "settings.json").is_symlink())
        self.assertEqual(len(self.our_hooks(json.loads(real.read_text()))), 1)

    def test_invalid_settings_is_refused(self):
        (self.base / "settings.json").write_text("{nope")
        self.run_cli("setup", code=1)
        self.assertEqual((self.base / "settings.json").read_text(), "{nope")

    def test_setup_reaches_profiles_through_link(self):
        self.run_cli("add", "work")
        self.run_cli("setup")
        work = json.loads((self.home / ".claude-work" / "settings.json").read_text())
        self.assertEqual(len(self.our_hooks(work)), 1)


class SetupWrapTests(ProfileCase):
    ORIGINAL = {"type": "command", "command": "node ~/.claude/statusline/dashboard.js", "padding": 2,
                "refreshInterval": 60}

    def setUp(self):
        super().setUp()
        self.run_cli("init", "--default", "personal")
        self.prefix = f"{self.bin / 'claude-profile'} statusline input | "

    def write(self, statusline):
        (self.base / "settings.json").write_text(json.dumps({"theme": "dark", "statusLine": statusline}))

    def installed(self):
        return json.loads((self.state / "installed.json").read_text())

    def wrap(self, statusline=None):
        self.write(statusline or self.ORIGINAL)
        self.run_cli("setup", "--statusline", "wrap")
        return self.settings()["statusLine"]

    def edit_command(self, command):
        s = self.settings()
        s["statusLine"]["command"] = command
        (self.base / "settings.json").write_text(json.dumps(s))

    def test_wrap_builds_the_entry_from_the_current_one(self):
        self.assertEqual(self.wrap(), {**self.ORIGINAL, "command": self.prefix + self.ORIGINAL["command"],
                                       "refreshInterval": 15})
        self.assertEqual(self.installed()["previous_statusline"], self.ORIGINAL)

    def test_refresh_interval_is_at_most_15(self):
        for given, expected in ((5, 5), (15, 15), (300, 15), (None, 15), ("x", 15)):
            with self.subTest(given=given):
                entry = {"type": "command", "command": "mine"}
                if given is not None:
                    entry["refreshInterval"] = given
                self.assertEqual(self.wrap(entry)["refreshInterval"], expected)

    def test_only_compound_commands_are_grouped(self):
        for command in ("a && b", "a; b", "a || b", "a &", "a\nb"):
            with self.subTest(command=command):
                self.assertEqual(self.wrap({"type": "command", "command": command})["command"],
                                 f"{self.prefix}{{\n{command}\n}}")
        self.assertEqual(self.wrap({"type": "command", "command": "a | b"})["command"], f"{self.prefix}a | b")

    def test_second_wrap_and_plain_setup_change_nothing(self):
        for command in ("mine", "cd x && y", "f() {\n cat\n}\nf"):
            with self.subTest(command=command):
                original = {"type": "command", "command": command}
                self.wrap(original)
                first, installed = (self.base / "settings.json").read_text(), self.installed()
                for argv in (("setup", "--statusline", "wrap"), ("setup",)):
                    self.run_cli(*argv)
                    self.assertEqual((self.base / "settings.json").read_text(), first)
                    self.assertEqual(self.installed(), installed)
                self.run_cli("setup", "--uninstall")
                self.assertEqual(self.settings()["statusLine"], original)

    def test_wrap_dry_run_writes_nothing(self):
        self.write(self.ORIGINAL)
        before = (self.base / "settings.json").read_text()
        out, _ = self.run_cli("setup", "--statusline", "wrap", "--dry-run")
        self.assertIn("statusline input | node", out)
        self.assertEqual((self.base / "settings.json").read_text(), before)
        self.assertFalse((self.state / "installed.json").exists())

    def test_wrap_refuses_what_it_cannot_wrap(self):
        for statusline, message in ((None, "no statusLine to wrap"), ({"type": "command"}, "no command to wrap"),
                                    ({"command": 5}, "no command to wrap"), ({"command": " "}, "no command to wrap"),
                                    ("text", "no command to wrap")):
            with self.subTest(statusline=statusline):
                self.write(statusline)
                before = (self.base / "settings.json").read_text()
                _, err = self.run_cli("setup", "--statusline", "wrap", code=1)
                self.assertIn(message, err)
                self.assertEqual((self.base / "settings.json").read_text(), before)
        for mode in ("full", "tag"):
            with self.subTest(mode=mode):
                (self.base / "settings.json").write_text("{}")
                self.run_cli("setup", "--statusline", mode)
                before = (self.base / "settings.json").read_text()
                _, err = self.run_cli("setup", "--statusline", "wrap", code=1)
                self.assertIn("already the claude-profiles one", err)
                self.assertEqual((self.base / "settings.json").read_text(), before)

    def test_none_and_both_uninstalls_restore_the_original(self):
        for command in (self.ORIGINAL["command"], "cd x && y", "  a; b "):
            for argv in (("setup", "--statusline", "none"), ("setup", "--uninstall"), ("uninstall",)):
                with self.subTest(command=command, argv=argv):
                    for name in ("claude-profile", "claude-profile-launch"):
                        if not (self.bin / name).exists():
                            (self.bin / name).symlink_to(ROOT / "bin" / name)
                    original = {**self.ORIGINAL, "command": command}
                    self.wrap(original)
                    self.run_cli(*argv)
                    self.assertEqual(self.settings()["statusLine"], original)

    def test_full_and_tag_after_wrap_keep_the_original_for_uninstall(self):
        for mode in ("full", "tag"):
            with self.subTest(mode=mode):
                self.wrap()
                self.run_cli("setup", "--statusline", mode)
                self.assertTrue(self.settings()["statusLine"]["command"].endswith(f"statusline {mode}"))
                self.assertEqual(self.installed()["previous_statusline"], self.ORIGINAL)
                self.run_cli("setup", "--uninstall")
                self.assertEqual(self.settings()["statusLine"], self.ORIGINAL)

    def test_lost_previous_statusline_is_recovered_from_the_command(self):
        for command in ("mine --x", "cd x && y"):
            for argv in (("setup", "--statusline", "none"), ("setup", "--uninstall")):
                with self.subTest(command=command, argv=argv):
                    self.wrap({"type": "command", "command": command})
                    (self.state / "installed.json").unlink()
                    self.run_cli(*argv)
                    self.assertEqual(self.settings()["statusLine"],
                                     {"type": "command", "command": command, "refreshInterval": 15})

    def test_hand_edited_command_wins_over_the_saved_one(self):
        for argv in (("setup", "--statusline", "none"), ("setup", "--uninstall")):
            for tail, expected in (("edited --y", "edited --y"), ("{\na\n} | {\nb\n}", "{\na\n} | {\nb\n}")):
                with self.subTest(argv=argv, tail=tail):
                    self.wrap()
                    self.edit_command(self.prefix + tail)
                    self.run_cli(*argv)
                    self.assertEqual(self.settings()["statusLine"]["command"], expected)
        self.wrap()
        self.edit_command(self.prefix + "edited --y")
        self.run_cli("setup", "--statusline", "full")
        self.assertEqual(self.installed()["previous_statusline"]["command"], "edited --y")

    def test_hand_edited_filter_part_never_drops_the_command(self):
        claude_profile = str(self.bin / "claude-profile")
        for head in ("statusline input|", "statusline  input 2>/dev/null | ", "statusline input 2>&1 | ",
                     "statusline full | ", "statusline tag; "):
            with self.subTest(head=head):
                self.wrap()
                self.edit_command(f"{claude_profile} {head}mine")
                self.run_cli("setup", "--uninstall")
                self.assertTrue(self.settings()["statusLine"]["command"].endswith("mine"))

    def test_wrap_follows_a_moved_bin_dir(self):
        self.wrap()
        spaced = self.tmp / "my bin"
        spaced.mkdir()
        (spaced / "claude-profile").symlink_to(self.bin / "claude-profile")
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(spaced)
        self.run_cli("setup", "--statusline", "wrap")
        self.assertEqual(self.settings()["statusLine"]["command"],
                         f"'{spaced / 'claude-profile'}' statusline input | {self.ORIGINAL['command']}")
        self.run_cli("setup", "--uninstall")
        self.assertEqual(self.settings()["statusLine"], self.ORIGINAL)


class SetupPluginTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.run_cli("init", "--default", "personal")
        self.plugin = self.home / ".local" / "share" / "claude-profiles" / "plugin"
        (self.plugin / ".claude-plugin").mkdir(parents=True)
        (self.plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "switch-profile"}')

    def plugin_dirs(self):
        return self.settings().get("env", {}).get("CLAUDE_CODE_PLUGIN_DIRS")

    def test_plugin_is_added_once_and_keeps_foreign_paths(self):
        (self.base / "settings.json").write_text(json.dumps({
            "theme": "dark", "env": {"FOO": "1", "CLAUDE_CODE_PLUGIN_DIRS": "/opt/mods:~/my-mod"}}))
        out, err = self.run_cli("setup", "--plugin")
        self.assertEqual(err, "")
        self.assertIn(f"/switch-profile plugin: {self.plugin}", out)
        self.assertEqual(self.plugin_dirs(), f"/opt/mods:~/my-mod:{self.plugin}")
        first = (self.base / "settings.json").read_text()
        self.run_cli("setup", "--plugin")
        self.assertEqual((self.base / "settings.json").read_text(), first)
        self.assertEqual(self.settings()["env"]["FOO"], "1")
        installed = json.loads((self.state / "installed.json").read_text())
        self.assertEqual(installed["plugin_dir"], str(self.plugin))

    def test_plugin_path_already_listed_is_not_duplicated(self):
        (self.base / "settings.json").write_text(json.dumps({
            "env": {"CLAUDE_CODE_PLUGIN_DIRS": f"{self.plugin}/:/opt/mods"}}))
        self.run_cli("setup", "--plugin")
        self.assertEqual(self.plugin_dirs(), f"{self.plugin}/:/opt/mods")

    def test_plain_setup_keeps_plugin_and_uninstall_removes_only_it(self):
        (self.base / "settings.json").write_text(json.dumps({
            "theme": "dark", "env": {"FOO": "1", "CLAUDE_CODE_PLUGIN_DIRS": "/opt/mods"}}))
        self.run_cli("setup", "--plugin")
        self.run_cli("setup")
        self.assertEqual(self.plugin_dirs(), f"/opt/mods:{self.plugin}")
        self.assertEqual(json.loads((self.state / "installed.json").read_text())["plugin_dir"], str(self.plugin))
        self.run_cli("setup", "--uninstall")
        self.assertEqual(self.settings(), {"theme": "dark", "env": {"FOO": "1", "CLAUDE_CODE_PLUGIN_DIRS": "/opt/mods"}})

    def test_uninstall_drops_emptied_env(self):
        self.run_cli("setup", "--plugin")
        self.assertEqual(self.plugin_dirs(), str(self.plugin))
        self.run_cli("uninstall")
        self.assertEqual(self.settings(), {"theme": "dark"})

    def test_dry_run_and_missing_plugin_warning(self):
        before = (self.base / "settings.json").read_text()
        out, _ = self.run_cli("setup", "--plugin", "--dry-run")
        self.assertIn("CLAUDE_CODE_PLUGIN_DIRS", out)
        self.assertEqual((self.base / "settings.json").read_text(), before)
        (self.plugin / ".claude-plugin" / "plugin.json").unlink()
        (self.plugin / ".claude-plugin").rmdir()
        _, err = self.run_cli("setup", "--plugin")
        self.assertIn("holds no plugin yet", err)
        self.assertEqual(self.plugin_dirs(), str(self.plugin))


class UninstallTests(ProfileCase):
    def test_uninstall_removes_commands_and_keeps_data(self):
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        self.run_cli("setup", "--statusline", "full")
        foreign = self.bin / "mine-claude"
        foreign.write_text("#!/bin/sh\n")
        out, _ = self.run_cli("uninstall")
        for name in ("personal-claude", "work-claude", "claude-profile", "claude-profile-launch"):
            self.assertFalse(os.path.lexists(self.bin / name), name)
        self.assertTrue(foreign.exists())
        self.assertTrue((self.home / ".claude-work" / ".claude.json").exists())
        self.assertTrue(self.config_file.exists())
        self.assertNotIn("statusLine", self.settings())
        self.assertEqual(self.settings().get("hooks"), None)
        self.assertIn(str(self.home / ".claude-work"), out)
        self.assertIn(str(self.config_file), out)


class StatuslineTagTests(ProfileCase):
    def test_tag(self):
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work", "--color", "blue")
        out, _ = self.run_cli("statusline", "tag", stdin='{"model": {}}')
        self.assertEqual(out, "\x1b[1m\x1b[38;2;80;200;120m[personal]\x1b[0m\n")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.home / ".claude-work")
        out, _ = self.run_cli("statusline", "tag", stdin="")
        self.assertEqual(out, "\x1b[1m\x1b[38;2;120;170;255m[work]\x1b[0m\n")

    def test_full_without_node_prints_tag(self):
        pydir = self.tmp / "py"
        pydir.mkdir()
        (pydir / "python3").symlink_to(sys.executable)
        rc, out, _ = self.run_bin(self.bin / "claude-profile", "statusline", "full",
                                  env={"PATH": f"{self.bin}:{pydir}"}, stdin="{}")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "\x1b[1m\x1b[38;2;80;200;120m[default]\x1b[0m")


if __name__ == "__main__":
    unittest.main()
