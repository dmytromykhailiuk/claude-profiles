import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin"
sys.path.insert(0, str(ROOT / "lib"))

from claude_profiles import cli


class ProfileCase(unittest.TestCase):
    link_bins = True

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._env = dict(os.environ)
        self.addCleanup(self._restore)
        self.home = self.tmp / "home"
        self.bin = self.home / ".local" / "bin"
        self.bin.mkdir(parents=True)
        self.base = self.home / ".claude"
        for d in ("skills", "hooks", "plugins", "projects"):
            (self.base / d).mkdir(parents=True)
        (self.base / "settings.json").write_text('{"theme": "dark"}')
        (self.base / "CLAUDE.md").write_text("# rules\n")
        (self.home / ".claude.json").write_text(json.dumps({
            "hasCompletedOnboarding": True, "installMethod": "native", "userID": "secret",
            "oauthAccount": {"emailAddress": "me@personal.test"},
            "projects": {"/repo/a": {"hasTrustDialogAccepted": True, "allowedTools": ["x"]},
                         "/repo/b": {"hasTrustDialogAccepted": False}}}))
        if self.link_bins:
            for name in ("claude-profile", "claude-profile-launch"):
                (self.bin / name).symlink_to(BIN / name)
        for var in ("CLAUDE_CONFIG_DIR", "CLAUDE_PROFILES_CONFIG", "CLAUDE_PROFILES_STATE", "CLAUDE_PROFILES_SOURCE"):
            os.environ.pop(var, None)
        os.environ["HOME"] = str(self.home)
        os.environ["XDG_CONFIG_HOME"] = str(self.home / ".config")
        os.environ["XDG_STATE_HOME"] = str(self.home / ".local" / "state")
        os.environ["XDG_DATA_HOME"] = str(self.home / ".local" / "share")
        os.environ["CLAUDE_PROFILE_BIN_DIR"] = str(self.bin)
        os.environ["PATH"] = f"{self.bin}:/usr/bin:/bin"
        self.config_file = self.home / ".config" / "claude-profiles" / "config.json"
        self.state = self.home / ".local" / "state" / "claude-profiles"

    def _restore(self):
        os.environ.clear()
        os.environ.update(self._env)

    def run_cli(self, *argv, code=0, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        old_stdin = sys.stdin
        if stdin is not None:
            sys.stdin = io.StringIO(stdin)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    rc = cli.main(list(argv))
                except SystemExit as e:
                    rc = e.code or 0
        finally:
            sys.stdin = old_stdin
        self.assertEqual(rc, code, f"stdout={out.getvalue()} stderr={err.getvalue()}")
        return out.getvalue(), err.getvalue()

    def config(self):
        return json.loads(self.config_file.read_text())

    def settings(self):
        return json.loads((self.base / "settings.json").read_text())

    def run_bin(self, path, *args, env=None, stdin=None):
        e = dict(os.environ, **(env or {}))
        r = subprocess.run([str(path), *args], capture_output=True, text=True, env=e, input=stdin)
        return r.returncode, r.stdout.strip(), r.stderr
