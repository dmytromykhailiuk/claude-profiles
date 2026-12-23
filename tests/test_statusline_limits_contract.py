import datetime as dt
import json
import os
import re
import shutil
import sys
import unittest

from _base import BIN, ProfileCase

SUB_AGENT = {"HERDR_ENV": "1", "HERDR_AGENT_ID": "writer-1a2b3c", "HERDR_AGENT_DEPTH": "1"}
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class StatuslineLimitsContractTests(ProfileCase):
    def setUp(self):
        super().setUp()
        for name in [n for n in os.environ if n.startswith("HERDR_")]:
            del os.environ[name]
        pydir = self.tmp / "py"
        pydir.mkdir()
        (pydir / "python3").symlink_to(sys.executable)
        os.environ["PATH"] = f"{pydir}:{os.environ['PATH']}"
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        self.work = {"CLAUDE_CONFIG_DIR": str(self.home / ".claude-work")}
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.five_reset = now + dt.timedelta(hours=2)
        self.seven_reset = now + dt.timedelta(days=3)
        self.stdin = json.dumps({"model": {"display_name": "Opus"}, "rate_limits": {
            "five_hour": {"used_percentage": 82, "resets_at": int(self.five_reset.timestamp())}}})

    def claude_profile(self, *args, env=None, stdin=None):
        rc, out, err = self.run_bin(BIN / "claude-profile", *args, env=env, stdin=stdin)
        self.assertEqual((rc, err), (0, ""), out)
        return out

    def report(self, profile, five, env=None):
        out = self.claude_profile(
            "limits", "report", "--session", f"sub-agent-on-{profile}",
            "--window", f"five_hour={five}@{self.five_reset.isoformat()}",
            "--window", f"seven_day=40@{self.seven_reset.isoformat()}",
            "--json", env={**SUB_AGENT, **(env or {})})
        self.assertEqual(json.loads(out)["profile"], profile)

    def limits(self, env=None):
        return json.loads(self.claude_profile("statusline", "input", env=env, stdin=self.stdin))["rate_limits"]

    def expected(self, five):
        return {"five_hour": {"used_percentage": five, "resets_at": int(self.five_reset.timestamp())},
                "seven_day": {"used_percentage": 40, "resets_at": int(self.seven_reset.timestamp())}}

    def test_sub_agent_report_reaches_the_root_of_the_same_profile_only(self):
        self.report("work", 100, env=self.work)
        self.assertEqual(self.limits(env=self.work), self.expected(100))
        self.assertEqual(self.claude_profile("statusline", "input", stdin=self.stdin), self.stdin)
        self.report("personal", 95)
        self.assertEqual(self.limits(), self.expected(95))
        self.assertEqual(self.limits(env=self.work), self.expected(100))

    def test_full_status_line_shows_the_reported_limit(self):
        node = shutil.which("node", path=self._env.get("PATH"))
        if node is None:
            self.skipTest("node not found")
        os.environ["PATH"] = f"{os.environ['PATH']}:{os.path.dirname(node)}"
        self.report("work", 100, env=self.work)
        out = self.claude_profile("statusline", "full", env={**self.work, "COLUMNS": "400"}, stdin=self.stdin)
        parts = ANSI.sub("", out).splitlines()[0].split(" │ ")
        five = next(p for p in parts if p.startswith("5h "))
        self.assertRegex(five, r"^5h ━+ 0% left ⟳ (2h 0m|1h 5\dm) \(")


if __name__ == "__main__":
    unittest.main()
