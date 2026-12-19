import json
import unittest

from _base import ProfileCase
from claude_profiles import sessions
from claude_profiles.config import load

OLD_ROWS = [
    {"session_id": "s-personal", "profile": "personal", "at": "2026-11-12T12:03:35"},
    {"session_id": "s-work", "profile": "work", "at": "2026-11-12T12:08:36"},
]


class MigrateLegacyTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.work = self.home / ".claude-work"
        self.work.mkdir()
        for item in ("shared", "vault", "statusline"):
            (self.base / item).mkdir(exist_ok=True)
        for item in ("shared", "vault"):
            (self.work / item).symlink_to(self.base / item)
        (self.work / "statusline").mkdir()
        shared = self.base / "shared"
        self.registry = shared / "claude-profiles.json"
        self.session_map = shared / "session-accounts.jsonl"
        self.registry.write_text(json.dumps({"profiles": {"work": {"config_dir": str(self.work), "color": "magenta"}}}))
        self.session_map.write_text("".join(json.dumps(r) + "\n" for r in OLD_ROWS))
        self.new_map = self.state / "sessions.jsonl"

    def snapshot(self):
        return (self.config_file.read_text() if self.config_file.exists() else None,
                self.new_map.read_text() if self.new_map.exists() else None)

    def test_migrates_registry_and_sessions_readable_through_config(self):
        self.run_cli("migrate-legacy")
        cfg = load()
        self.assertEqual(cfg.default, "personal")
        self.assertEqual(str(cfg.base_dir), str(self.base))
        self.assertEqual(cfg.others(), ["work"])
        self.assertEqual(str(cfg.profile_dir("work")), str(self.work))
        self.assertEqual(cfg.color_of("work"), "magenta")
        self.assertEqual(self.config()["shared"]["extra"], ["shared", "vault"])
        self.assertEqual(sessions.profile_of(cfg, "s-work"), "work")
        self.assertEqual(sessions.profile_of(cfg, "s-personal"), "personal")
        self.assertEqual(sessions.profile_of(cfg, "unknown"), "personal")

    def test_repeated_run_changes_nothing_and_old_files_stay(self):
        old = (self.registry.read_text(), self.session_map.read_text())
        self.run_cli("migrate-legacy")
        first = self.snapshot()
        out, _ = self.run_cli("migrate-legacy")
        self.assertEqual(self.snapshot(), first)
        self.assertIn("nothing to migrate", out)
        self.assertEqual((self.registry.read_text(), self.session_map.read_text()), old)
        self.assertEqual(len(self.new_map.read_text().splitlines()), 2)

    def test_dry_run_writes_nothing(self):
        out, _ = self.run_cli("migrate-legacy", "--dry-run", "--json")
        report = json.loads(out)
        self.assertTrue(report["dry_run"])
        self.assertTrue(report["config"]["changed"])
        self.assertEqual(report["config"]["profiles_added"], ["work"])
        self.assertEqual(report["sessions"]["added"], 2)
        self.assertFalse(self.config_file.exists())
        self.assertFalse(self.new_map.exists())

    def test_existing_sessions_kept_and_not_duplicated(self):
        self.new_map.parent.mkdir(parents=True)
        mine = json.dumps({"session_id": "s-new", "profile": "work", "at": "2026-12-01T00:00:00"})
        self.new_map.write_text(mine + "\n" + json.dumps(OLD_ROWS[0]) + "\n")
        self.run_cli("migrate-legacy")
        lines = self.new_map.read_text().splitlines()
        self.assertEqual(lines[0], mine)
        self.assertEqual(len(lines), 3)
        self.assertEqual(sessions.profile_of(load(), "s-new"), "work")

    def test_existing_config_is_merged_not_overwritten(self):
        self.run_cli("init", "--default", "personal")
        self.run_cli("migrate-legacy")
        cfg = self.config()
        self.assertEqual(cfg["profiles"]["work"], {"config_dir": str(self.work), "color": "magenta"})
        self.assertEqual(cfg["default_profile"], "personal")

    def test_missing_legacy_files_is_a_no_op(self):
        self.registry.unlink()
        self.session_map.unlink()
        out, _ = self.run_cli("migrate-legacy")
        self.assertIn("nothing to migrate", out)
        self.assertFalse(self.config_file.exists())


if __name__ == "__main__":
    unittest.main()
