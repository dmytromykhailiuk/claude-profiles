import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import unittest

from _base import ProfileCase

from claude_profiles import statusline

NOW = dt.datetime(2026, 1, 10, 12, 0, tzinfo=dt.timezone.utc)
EPOCH = int(NOW.timestamp())


def own(percent, offset=None):
    window = {"used_percentage": percent}
    if offset is not None:
        window["resets_at"] = EPOCH + offset
    return window


def snap(percent, offset=None):
    resets = None if offset is None else (NOW + dt.timedelta(seconds=offset)).isoformat()
    return {"percent_used": percent, "resets_at": resets}


class FreshLimitsTests(unittest.TestCase):
    def check(self, own_window, snap_window, expected):
        for kind in ("five_hour", "seven_day"):
            with self.subTest(kind=kind):
                limits = None if own_window is None else {kind: own_window}
                snapshot = None if snap_window is None else {"windows": {kind: snap_window}}
                self.assertEqual(statusline.fresh_limits(limits, snapshot, NOW),
                                 {} if expected is None else {kind: expected})

    def test_same_window_higher_percent_wins(self):
        self.check(own(82, 3600), snap(100.0, 3600), own(100, 3600))
        self.check(own(82, 3600), snap(40.0, 3600), own(82, 3600))
        self.check(own(82, 3600), snap(90.0, 3900), own(90, 3900))
        self.check(own(82, 3600), snap(90.0, 3300), own(90, 3300))

    def test_other_window_later_reset_wins(self):
        self.check(own(82, 3600), snap(5.0, 3901), own(5, 3901))
        self.check(own(5, 3901), snap(82.0, 3600), own(5, 3901))

    def test_own_without_reset_is_live_and_compared_by_percent(self):
        self.check(own(50), snap(60.0, 3600), own(60, 3600))
        self.check(own(50), snap(40.0, 3600), own(50))
        self.check(own(50), snap(60.0, -1), own(50))

    def test_snapshot_without_reset_is_ignored(self):
        self.check(own(50, 3600), snap(90.0), own(50, 3600))
        self.check(own(50, -1), snap(90.0), {"used_percentage": 0})
        self.check(None, snap(90.0), None)

    def test_only_one_live_wins(self):
        self.check(own(90, -1), snap(10.0, 3600), own(10, 3600))
        self.check(own(10, 3600), snap(90.0, -1), own(10, 3600))
        self.check(None, snap(10.0, 3600), own(10, 3600))
        self.check(own(10, 3600), None, own(10, 3600))

    def test_expired_only_is_zero(self):
        self.check(own(90, -1), snap(90.0, -1), {"used_percentage": 0})
        self.check(own(90, 0), None, {"used_percentage": 0})
        self.check(None, snap(90.0, -1), {"used_percentage": 0})

    def test_neither_stays_absent(self):
        self.check(None, None, None)

    def test_snapshot_value_is_floored_and_own_value_is_untouched(self):
        self.check(own(82, 3600), snap(99.9, 3600), own(99, 3600))
        extra = {**own(82.5, 3600), "extra": 1}
        self.check(extra, snap(40.0, 3600), extra)

    def test_windows_are_independent_and_other_keys_are_kept(self):
        limits = {"five_hour": own(82, 3600), "seven_day": own(30, 90000), "spend_limit": {"used_percentage": 7}}
        snapshot = {"windows": {"five_hour": snap(100.0, 3600), "seven_day": snap(20.0, 90000)}}
        self.assertEqual(statusline.fresh_limits(limits, snapshot, NOW), {**limits, "five_hour": own(100, 3600)})
        self.assertEqual(limits["five_hour"], own(82, 3600))

    def test_malformed_values_do_not_win(self):
        self.check(own(50, 3600), {"percent_used": "x", "resets_at": 5}, own(50, 3600))
        self.check({"used_percentage": None}, snap(10.0, 3600), own(10, 3600))
        self.check({"used_percentage": None}, None, {"used_percentage": None})


class StatuslineInputCase(ProfileCase):
    def setUp(self):
        super().setUp()
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        pydir = self.tmp / "py"
        pydir.mkdir()
        (pydir / "python3").symlink_to(sys.executable)
        os.environ["PATH"] = f"{pydir}:{os.environ['PATH']}"
        self.reset = int(dt.datetime.now(dt.timezone.utc).timestamp()) + 7200

    def snapshot(self, profile, percent):
        path = self.state / "usage" / f"{profile}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        resets = dt.datetime.fromtimestamp(self.reset, dt.timezone.utc).isoformat()
        path.write_text(json.dumps({"windows": {"five_hour": {"percent_used": percent, "resets_at": resets}}}))

    def payload(self, **extra):
        return json.dumps({"model": {"display_name": "Опус"}, "rate_limits": {
            "five_hour": {"used_percentage": 82, "resets_at": self.reset}}, **extra}, ensure_ascii=False)

    def filter(self, stdin, env=None):
        r = subprocess.run([str(self.bin / "claude-profile"), "statusline", "input"], input=stdin,
                           capture_output=True, env={**os.environ, **(env or {})})
        self.assertEqual((r.returncode, r.stderr), (0, b""))
        return r.stdout

    def percent(self, output):
        return json.loads(output)["rate_limits"]["five_hour"]["used_percentage"]


class StatuslineInputTests(StatuslineInputCase):
    def test_profile_comes_from_the_config_dir(self):
        self.snapshot("work", 100.0)
        raw = self.payload().encode()
        self.assertEqual(self.filter(raw), raw)
        out = self.filter(raw, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude-work")})
        self.assertEqual(self.percent(out), 100)
        self.assertEqual(json.loads(out)["model"]["display_name"], "Опус")
        self.snapshot("personal", 90.0)
        self.assertEqual(self.percent(self.filter(raw)), 90)

    def test_unknown_profile_and_unreadable_snapshot_pass_through(self):
        raw = self.payload().encode()
        self.snapshot("other", 100.0)
        self.assertEqual(self.filter(raw, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude-other")}), raw)
        self.snapshot("personal", 100.0)
        (self.state / "usage" / "personal.json").write_text("{nope")
        self.assertEqual(self.filter(raw), raw)

    def test_broken_input_passes_through_byte_for_byte(self):
        self.snapshot("personal", 100.0)
        for raw in (b"", b"{nope\r\n", b"[1, 2]\n", b"null", b'"\xff\xfe"', b"\xff{"):
            with self.subTest(raw=raw):
                self.assertEqual(self.filter(raw), raw)

    def test_broken_config_passes_through(self):
        self.snapshot("personal", 100.0)
        raw = self.payload().encode()
        for text in ("{nope", '{"default_profile": []}'):
            with self.subTest(config=text):
                self.config_file.write_text(text)
                self.assertEqual(self.filter(raw), raw)

    def test_reader_that_quits_early_causes_no_error(self):
        read_end, write_end = os.pipe()
        os.close(read_end)
        try:
            r = subprocess.run([str(self.bin / "claude-profile"), "statusline", "input"], input=b"x" * 200000,
                               stdout=write_end, stderr=subprocess.PIPE)
        finally:
            os.close(write_end)
        self.assertEqual((r.returncode, r.stderr), (0, b""))

    def test_full_hands_the_fresh_input_to_node(self):
        self.snapshot("personal", 100.0)
        node = self.tmp / "node-bin" / "node"
        node.parent.mkdir()
        node.write_text("#!/bin/sh\nexec cat\n")
        node.chmod(0o755)
        path = f"{node.parent}:{os.environ['PATH']}"
        raw = self.payload(padding="x" * 200000)
        rc, out, err = self.run_bin(self.bin / "claude-profile", "statusline", "full", env={"PATH": path}, stdin=raw)
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(self.percent(out), 100)
        rc, out, _ = self.run_bin(self.bin / "claude-profile", "statusline", "full", env={"PATH": path}, stdin="{nope")
        self.assertEqual((rc, out), (0, "{nope"))


class WrappedShellTests(StatuslineInputCase):
    def test_wrapped_commands_get_the_fresh_limits_in_a_real_shell(self):
        self.snapshot("personal", 100.0)
        spaced = self.tmp / "my bin"
        spaced.mkdir()
        (spaced / "claude-profile").symlink_to(self.bin / "claude-profile")
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(spaced)
        stub = self.home / "stub.py"
        stub.write_text("import json, sys\n"
                        "print(json.load(sys.stdin)['rate_limits']['five_hour']['used_percentage'])\n")
        python = sys.executable
        shells = [s for s in ("/bin/sh", "/bin/bash", shutil.which("zsh")) if s and os.path.exists(s)]
        for command, expected in ((f"'{python}' ~/stub.py", "100"),
                                  (f"cd ~ && '{python}' stub.py", "100"),
                                  (f"echo first; '{python}' ~/stub.py", "first\n100"),
                                  (f"false || '{python}' ~/stub.py", "100"),
                                  (f"cd ~\n'{python}' stub.py # end", "100"),
                                  (f"'{python}' ~/stub.py | tr 1 7", "700")):
            (self.base / "settings.json").write_text(json.dumps({"statusLine": {"type": "command",
                                                                                "command": command}}))
            self.run_cli("setup", "--statusline", "wrap")
            wrapped = self.settings()["statusLine"]["command"]
            for shell in shells:
                with self.subTest(command=command, shell=shell):
                    r = subprocess.run([shell, "-c", wrapped], input=self.payload(), capture_output=True, text=True)
                    self.assertEqual((r.returncode, r.stdout.strip(), r.stderr), (0, expected, ""))


if __name__ == "__main__":
    unittest.main()
