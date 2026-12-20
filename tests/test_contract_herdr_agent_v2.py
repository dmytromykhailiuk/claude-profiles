import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _base import ROOT

from claude_profiles import switch

SIBLING = ROOT.parent / "herdr-agents"
AGENT_BIN = SIBLING / "skills" / "herdr-agent" / "bin" / "herdr-agent"
AGENT_LIB = SIBLING / "skills" / "herdr-agent" / "lib"
FAKES = SIBLING / "tests" / "fakes"
FAKE_HERDR = FAKES / "herdr"
OLD_COMMIT = "97dbf4d"

SCRUB_PREFIXES = ("HERDR_", "CLAUDE_", "ANTHROPIC_")
KEYS = ("switched", "skipped", "failed", "untrusted")
ROOT_SID = "contract-root"


def _git_has_commit(commit: str) -> bool:
    if not shutil.which("git") or not shutil.which("tar") or not SIBLING.is_dir():
        return False
    r = subprocess.run(["git", "-C", str(SIBLING), "cat-file", "-e", f"{commit}^{{commit}}"],
                       capture_output=True, stdin=subprocess.DEVNULL)
    return r.returncode == 0


def _extract_old_cli(dest: Path) -> Path:
    archive = subprocess.run(["git", "-C", str(SIBLING), "archive", OLD_COMMIT, "skills/herdr-agent"],
                             capture_output=True, check=True, stdin=subprocess.DEVNULL)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)
    return dest / "skills" / "herdr-agent" / "bin" / "herdr-agent"


def _make_shim(path: Path, real: Path, log: Path) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        f"exec '{real}' \"$@\"\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@unittest.skipUnless(AGENT_BIN.is_file() and FAKE_HERDR.is_file(), "sibling herdr-agents checkout not found")
class ContractBase(unittest.TestCase):
    def setUp(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="cp-contract2-")))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = self.root / "home"
        self.tmp = self.root / "tmp"
        self.state = self.root / "state"
        self.data = self.root / "data"
        for d in (self.home, self.tmp, self.state, self.data, self.root / "agents"):
            d.mkdir(parents=True)
        self.fake_state = self.root / "fake-herdr.json"
        env = {k: v for k, v in os.environ.items() if not k.startswith(SCRUB_PREFIXES)}
        env.update(
            HOME=str(self.home),
            XDG_CONFIG_HOME=str(self.home / ".config"),
            XDG_STATE_HOME=str(self.home / ".local" / "state"),
            XDG_DATA_HOME=str(self.home / ".local" / "share"),
            XDG_CACHE_HOME=str(self.home / ".cache"),
            TMPDIR=str(self.tmp),
            HERDR_ENV="1",
            HERDR_WORKSPACE_ID="w1",
            HERDR_PANE_ID="w1:p1",
            HERDR_TAB_ID="w1:t1",
            HERDR_AGENT=str(AGENT_BIN),
            HERDR_AGENTS_STATE_DIR=str(self.state),
            HERDR_AGENTS_DATA_DIR=str(self.data),
            HERDR_AGENT_ROOT=str(self.root / "agents"),
            HERDR_CONFIG_PATH=str(self.home / ".config" / "herdr" / "config.toml"),
            FAKE_HERDR_STATE=str(self.fake_state),
            PATH=f"{FAKES}:/usr/bin:/bin",
            PYTHONDONTWRITEBYTECODE="1",
        )
        self.env = env
        self.marker = self.state / "switching" / f"{ROOT_SID}.json"
        self.argv_log = self.root / "argv.log"

    def shim_for(self, real: Path) -> str:
        shim = _make_shim(self.root / "herdr-agent-shim", real, self.argv_log)
        self.env["HERDR_AGENT"] = str(shim)
        return str(shim)

    def calls(self) -> list[list[str]]:
        if not self.argv_log.is_file():
            return []
        return [line.split() for line in self.argv_log.read_text().splitlines() if line.strip()]

    def calls_with(self, *needles: str) -> list[list[str]]:
        return [c for c in self.calls() if all(n in c for n in needles)]

    def hold_lock(self):
        path = self.state / "restore.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "w")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(f.close)
        return f


class NewCliContractTest(ContractBase):
    def setUp(self):
        super().setUp()
        self.agent = self.shim_for(AGENT_BIN)

    def test_probe_sees_the_new_flags_in_help(self):
        self.assertTrue(switch.supports_hold(self.agent, self.env))
        help_out = subprocess.run([str(AGENT_BIN), "switch-profile", "--help"], capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, env=self.env).stdout
        for flag in ("--hold-pid", "--release", "--working-timeout"):
            self.assertIn(flag, help_out)

    def test_raw_json_carries_the_live_key(self):
        r = subprocess.run([str(AGENT_BIN), "switch-profile", "--root", ROOT_SID, "--config-dir", "", "--json"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        doc = json.loads(r.stdout)
        self.assertIn("live", doc)
        self.assertEqual(doc["live"], [])

    def test_hold_run_keeps_marker_until_release(self):
        code, data = switch.run_herdr_switch(ROOT_SID, "", "personal", False, env=self.env, agent=self.agent,
                                             timeout=60, hold_pid=os.getpid(), working_timeout=30)
        self.assertEqual(code, 0, data)
        self.assertNotIn("error", data)
        self.assertEqual(data["live"], [])
        for key in KEYS:
            self.assertEqual(data[key], [], key)

        run_calls = self.calls_with("--root", ROOT_SID, "--json")
        self.assertEqual(len(run_calls), 1, self.calls())
        argv = run_calls[0]
        self.assertEqual(argv[0], "switch-profile")
        self.assertEqual(argv[argv.index("--hold-pid") + 1], str(os.getpid()))
        self.assertEqual(argv[argv.index("--working-timeout") + 1], "30")

        self.assertTrue(self.marker.is_file(), "the tree marker must outlive a --hold-pid run")
        doc = json.loads(self.marker.read_text())
        self.assertEqual(doc["root_session_id"], ROOT_SID)
        self.assertEqual(doc["by_pid"], os.getpid())
        self.assertEqual(doc["target_config_dir"], "")

        rc, msg = switch.release_tree(self.agent, ROOT_SID, self.env)
        self.assertEqual(rc, 0, msg)
        self.assertFalse(self.marker.exists())
        release_calls = self.calls_with("--release")
        self.assertEqual(len(release_calls), 1, self.calls())
        self.assertEqual(release_calls[0][release_calls[0].index("--root") + 1], ROOT_SID)

    def test_held_marker_is_the_one_the_spawn_side_reads(self):
        code, data = switch.run_herdr_switch(ROOT_SID, "", "personal", False, env=self.env, agent=self.agent,
                                             timeout=60, hold_pid=os.getpid(), working_timeout=30)
        self.assertEqual(code, 0, data)
        probe = ("import sys, json; sys.path.insert(0, sys.argv[1]); "
                 "from herdragent.results import tree_switching; "
                 "print(json.dumps(tree_switching(sys.argv[2])))")
        r = subprocess.run([sys.executable, "-I", "-c", probe, str(AGENT_LIB), ROOT_SID], capture_output=True,
                           text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        doc = json.loads(r.stdout)
        self.assertIsNotNone(doc)
        self.assertEqual(doc["by_pid"], os.getpid())
        switch.release_tree(self.agent, ROOT_SID, self.env)
        r = subprocess.run([sys.executable, "-I", "-c", probe, str(AGENT_LIB), ROOT_SID], capture_output=True,
                           text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(json.loads(r.stdout), None)

    def test_run_without_hold_pid_leaves_no_marker(self):
        code, data = switch.run_herdr_switch(ROOT_SID, "", "personal", False, env=self.env, agent=self.agent,
                                             timeout=60)
        self.assertEqual(code, 0, data)
        self.assertFalse(self.marker.exists())

    def test_check_writes_no_marker(self):
        code, data = switch.run_herdr_switch(ROOT_SID, "", "personal", True, env=self.env, agent=self.agent,
                                             timeout=60, hold_pid=os.getpid(), working_timeout=30)
        self.assertEqual(code, 0, data)
        self.assertEqual(data["live"], [])
        self.assertFalse(self.marker.exists())

    def test_lock_busy_exits_8_and_leaves_no_marker(self):
        self.hold_lock()
        code, data = switch.run_herdr_switch(ROOT_SID, "", "personal", False, env=self.env, agent=self.agent,
                                             timeout=60, hold_pid=os.getpid(), working_timeout=30)
        self.assertEqual(code, 8, data)
        self.assertTrue(data.get("error"), data)
        self.assertFalse(self.marker.exists())


class PaneStatusContractTest(ContractBase):
    def seed_pane(self, status: str):
        self.fake_state.write_text(json.dumps({"panes": {"w1:p1": {
            "pane_id": "w1:p1", "tab_id": "w1:t1", "workspace_id": "w1", "terminal_id": "term_1", "cwd": "/",
            "agent_status": status,
        }}}))

    def herdr(self) -> str:
        found = shutil.which("herdr", path=self.env["PATH"])
        self.assertEqual(found, str(FAKE_HERDR))
        return found

    def test_working_then_idle(self):
        herdr = self.herdr()
        self.seed_pane("working")
        self.assertEqual(switch.pane_status(herdr, "w1:p1", self.env), "working")
        self.seed_pane("idle")
        status = switch.pane_status(herdr, "w1:p1", self.env)
        self.assertEqual(status, "idle")
        self.assertNotEqual(status, "working")

    def test_blocked_and_unknown_are_not_working(self):
        herdr = self.herdr()
        for state in ("blocked", "unknown"):
            self.seed_pane(state)
            self.assertEqual(switch.pane_status(herdr, "w1:p1", self.env), state)

    def test_unknown_pane_gives_none_without_raising(self):
        herdr = self.herdr()
        self.seed_pane("working")
        self.assertIsNone(switch.pane_status(herdr, "w1:p99", self.env))
        self.assertIsNone(switch.pane_status(herdr, "", self.env))
        self.assertIsNone(switch.pane_status("", "w1:p1", self.env))


@unittest.skipUnless(_git_has_commit(OLD_COMMIT), f"git or commit {OLD_COMMIT} of herdr-agents not available")
@unittest.skipUnless(AGENT_BIN.is_file() and FAKE_HERDR.is_file(), "sibling herdr-agents checkout not found")
class OldCliContractTest(ContractBase):
    @classmethod
    def setUpClass(cls):
        cls.old_dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="cp-old-cli-")))
        try:
            cls.old_bin = _extract_old_cli(cls.old_dir)
        except (subprocess.CalledProcessError, OSError) as exc:
            shutil.rmtree(cls.old_dir, True)
            raise unittest.SkipTest(f"cannot extract herdr-agents {OLD_COMMIT}: {exc}")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.old_dir, True)

    def setUp(self):
        super().setUp()
        self.agent = self.shim_for(self.old_bin)

    def test_the_extracted_cli_is_the_old_one(self):
        self.assertTrue(self.old_bin.is_file())
        self.assertIn(str(self.old_dir), str(self.old_bin))
        help_out = subprocess.run([str(self.old_bin), "switch-profile", "--help"], capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, env=self.env)
        self.assertNotIn("--hold-pid", help_out.stdout + help_out.stderr)

    def test_probe_says_no_new_flags(self):
        self.assertFalse(switch.supports_hold(self.agent, self.env))

    def test_old_cli_rejects_the_new_flags(self):
        code, data = switch.run_herdr_switch(ROOT_SID, "", "personal", False, env=self.env, agent=self.agent,
                                             timeout=60, hold_pid=os.getpid(), working_timeout=30)
        self.assertEqual(code, 2, data)
        self.assertTrue(data["error"])

    def test_run_without_new_flags_succeeds_and_derives_live(self):
        code, data = switch.run_herdr_switch(ROOT_SID, "", "personal", False, env=self.env, agent=self.agent,
                                             timeout=60)
        self.assertEqual(code, 0, data)
        self.assertNotIn("error", data)
        argv = self.calls_with("--root", ROOT_SID, "--json")[0]
        for flag in ("--hold-pid", "--working-timeout", "--release"):
            self.assertNotIn(flag, argv)
        self.assertEqual(data["live"], [e["id"] for e in data["switched"] + data["failed"]])
        self.assertEqual(data["live"], [])

    def test_old_json_has_no_live_key_and_cp_derives_it(self):
        r = subprocess.run([str(self.old_bin), "switch-profile", "--root", ROOT_SID, "--config-dir", "", "--json"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        doc = json.loads(r.stdout)
        self.assertNotIn("live", doc)
        doc["switched"] = [{"id": "a"}]
        doc["failed"] = [{"id": "b", "error": "x"}]
        out = switch._result(doc)
        self.assertEqual(out["live"], ["a", "b"])

    def test_lock_busy_exits_3_and_is_treated_as_a_refusal(self):
        self.hold_lock()
        code, data = switch.run_herdr_switch(ROOT_SID, "", "personal", False, env=self.env, agent=self.agent,
                                             timeout=60)
        self.assertEqual(code, 3, data)
        self.assertTrue(data.get("error"), data)


if __name__ == "__main__":
    unittest.main()
