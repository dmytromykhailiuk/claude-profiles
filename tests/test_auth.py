import datetime as dt
import json
import os
import sys
import time
import unittest
from unittest import mock

from _base import ProfileCase

from claude_profiles import auth

FAKE_CLAUDE = r'''#!@PYTHON@
import json, os, sys, time

with open(os.environ["FAKE_AUTH_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "config_dir": os.environ.get("CLAUDE_CONFIG_DIR")}) + "\n")
with open(os.environ["FAKE_AUTH_REPLY"]) as f:
    reply = json.load(f)
time.sleep(reply.get("sleep", 0))
sys.stdout.write(reply["raw"] if "raw" in reply else json.dumps(reply.get("data", {})))
sys.exit(reply.get("code", 0))
'''


def iso(delta):
    return (dt.datetime.now(dt.timezone.utc) + delta).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class AuthStatusTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.claude = self.tmp / "fake-claude"
        self.claude.write_text(FAKE_CLAUDE.replace("@PYTHON@", sys.executable))
        self.claude.chmod(0o755)
        self.reply = self.tmp / "reply.json"
        self.calls = self.tmp / "calls.jsonl"
        self.env = {"PATH": os.environ["PATH"], "FAKE_AUTH_REPLY": str(self.reply),
                    "FAKE_AUTH_LOG": str(self.calls), auth.CLAUDE_BIN_ENV: str(self.claude),
                    "CLAUDE_CONFIG_DIR": str(self.home / ".claude-from")}

    def answer(self, **reply):
        self.reply.write_text(json.dumps(reply))

    def status(self, launch_dir=None):
        return auth.auth_status(launch_dir, self.env)

    def logged(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def test_logged_in_without_expiry(self):
        self.answer(data={"loggedIn": True, "loginExpiresAt": None})
        self.assertEqual(self.status(), (True, "logged in"))
        self.answer(data={"loggedIn": True})
        self.assertTrue(self.status()[0])
        self.answer(data={"loggedIn": True, "loginExpiresAt": ""})
        self.assertTrue(self.status()[0])
        [first, *_] = self.logged()
        self.assertEqual(first["argv"], ["auth", "status", "--json"])

    def test_not_logged_in(self):
        self.answer(code=1, data={"loggedIn": False, "loginExpiresAt": None})
        self.assertEqual(self.status(), (False, "loggedIn is false"))
        self.answer(code=0, data={"loggedIn": False})
        self.assertEqual(self.status(), (False, "loggedIn is false"))
        self.answer(code=0, data={"email": "x"})
        self.assertEqual(self.status(), (False, "loggedIn is null"))

    def test_nonzero_exit_wins_over_logged_in(self):
        self.answer(code=1, data={"loggedIn": True, "loginExpiresAt": None})
        ok, detail = self.status()
        self.assertFalse(ok)
        self.assertIn("claude auth status exited 1", detail)

    def test_expiry(self):
        self.answer(data={"loggedIn": True, "loginExpiresAt": iso(dt.timedelta(hours=3))})
        ok, detail = self.status()
        self.assertTrue(ok, detail)
        self.assertIn("logged in until", detail)
        for delta in (dt.timedelta(minutes=4), dt.timedelta(minutes=-10)):
            with self.subTest(delta=delta):
                self.answer(data={"loggedIn": True, "loginExpiresAt": iso(delta)})
                ok, detail = self.status()
                self.assertFalse(ok)
                self.assertIn("the login expires at", detail)
        self.answer(data={"loggedIn": True, "loginExpiresAt": "soon"})
        self.assertEqual(self.status(), (False, "cannot read loginExpiresAt 'soon'"))

    def test_expiry_as_epoch_milliseconds(self):
        later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).timestamp()
        self.answer(data={"loggedIn": True, "loginExpiresAt": int(later * 1000)})
        self.assertTrue(self.status()[0])
        self.answer(data={"loggedIn": True, "loginExpiresAt": int(time.time() * 1000)})
        self.assertFalse(self.status()[0])

    def test_bad_output(self):
        self.answer(raw="not json")
        self.assertEqual(self.status(), (False, "claude auth status printed no JSON object"))
        self.answer(code=2, raw="boom")
        self.assertEqual(self.status(), (False, "claude auth status exited 2: boom"))

    def test_config_dir_of_the_target(self):
        self.answer(data={"loggedIn": True})
        self.status(self.home / ".claude-work")
        self.status(None)
        self.assertEqual([c["config_dir"] for c in self.logged()], [str(self.home / ".claude-work"), None])
        self.assertEqual(self.env["CLAUDE_CONFIG_DIR"], str(self.home / ".claude-from"))

    def test_timeout(self):
        self.answer(sleep=5, data={"loggedIn": True})
        started = time.monotonic()
        with mock.patch.object(auth, "TIMEOUT", 0.5):
            ok, detail = self.status()
        self.assertFalse(ok)
        self.assertEqual(detail, "claude auth status timed out after 0.5s")
        self.assertLess(time.monotonic() - started, 4)

    def test_default_timeout_is_15s(self):
        self.assertEqual(auth.TIMEOUT, 15.0)

    def test_binary_lookup(self):
        self.answer(data={"loggedIn": True})
        env = dict(self.env)
        del env[auth.CLAUDE_BIN_ENV]
        env["PATH"] = str(self.tmp / "empty")
        self.assertEqual(auth.auth_status(None, env), (False, "claude not found in PATH"))
        (self.tmp / "empty").mkdir()
        (self.tmp / "empty" / "claude").symlink_to(self.claude)
        self.assertTrue(auth.auth_status(None, env)[0])
        env[auth.CLAUDE_BIN_ENV] = str(self.tmp / "missing")
        ok, detail = auth.auth_status(None, env)
        self.assertFalse(ok)
        self.assertIn("cannot run", detail)


if __name__ == "__main__":
    unittest.main()
