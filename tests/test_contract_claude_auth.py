import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from _base import ROOT  # noqa: F401  (puts lib on sys.path)

from claude_profiles import auth

REAL_CLAUDE = shutil.which("claude")
ORIGINAL_PATH = os.environ.get("PATH", "")


@unittest.skipUnless(REAL_CLAUDE, "claude is not in PATH")
class ClaudeAuthStatusContractTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="cp-auth-contract-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "home"
        self.config = self.root / "config"
        self.home.mkdir()
        self.config.mkdir()
        self.env = {
            "PATH": ORIGINAL_PATH,
            "HOME": str(self.home),
            "TMPDIR": str(self.root),
            auth.CLAUDE_BIN_ENV: REAL_CLAUDE,
        }

    def test_raw_cli_contract_on_empty_profile(self):
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(self.config))
        r = subprocess.run([REAL_CLAUDE, "auth", "status", "--json"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=env, timeout=auth.TIMEOUT)
        shown = f"exit={r.returncode} stdout={r.stdout!r} stderr={r.stderr!r}"
        self.assertEqual(r.returncode, 1, shown)
        try:
            data = json.loads(r.stdout)
        except ValueError:
            self.fail(f"stdout is not JSON: {shown}")
        self.assertIsInstance(data, dict, shown)
        self.assertIs(data.get("loggedIn"), False, shown)
        self.assertIn("loginExpiresAt", data, shown)

    def test_auth_status_reports_not_logged_in(self):
        started = time.monotonic()
        ok, detail = auth.auth_status(self.config, env=self.env)
        elapsed = time.monotonic() - started
        self.assertIs(ok, False, detail)
        self.assertTrue(detail.strip())
        self.assertLess(elapsed, auth.TIMEOUT)

    def test_nothing_leaks_outside_the_temp_profile(self):
        calls = []
        real_run = subprocess.run

        def spy(*args, **kwargs):
            calls.append((args, kwargs))
            return real_run(*args, **kwargs)

        with mock.patch.object(auth.subprocess, "run", spy):
            auth.auth_status(self.config, env=self.env)

        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        seen_env = kwargs["env"]
        self.assertEqual(seen_env["CLAUDE_CONFIG_DIR"], str(self.config))
        self.assertEqual(seen_env["HOME"], str(self.home))
        blob = json.dumps([list(args[0]), {k: v for k, v in seen_env.items() if k != "PATH"}])
        for real in (".claude-work", str(Path.home() / ".claude")):
            self.assertNotIn(real, blob)
        self.assertEqual(list(self.home.iterdir()), [])
        stray = [p.name for p in self.root.iterdir() if p.name not in ("home", "config")]
        self.assertEqual(stray, [])


if __name__ == "__main__":
    unittest.main()
