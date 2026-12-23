import fcntl
import os
import sys
import unittest

import test_contract_herdr_agent_v2 as herdr_contract
import test_switch

from claude_profiles import sessions, switch

SID = test_switch.SID

LOCK_RACE_SHIM = r'''#!@PYTHON@
import fcntl, json, os, subprocess, sys

REAL = "@REAL@"
argv = sys.argv[1:]
if "--help" in argv or "--release" in argv:
    os.execv(REAL, [REAL, *argv])
mode = "check" if "--check" in argv else "run"
state = os.environ["HERDR_AGENTS_STATE_DIR"]
events = os.environ["FAKE_EVENTS"]
with open(events) as f:
    first = not any(e["event"] == "real-agent" and e["mode"] == mode for e in map(json.loads, f))
lock = None
if first:
    lock = open(os.path.join(state, "restore.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
code = subprocess.call([REAL, *argv])
marker = os.path.join(state, "switching", argv[argv.index("--root") + 1] + ".json")
with open(events, "a") as f:
    f.write(json.dumps({"event": "real-agent", "mode": mode, "code": code,
                        "marker": os.path.exists(marker)}) + "\n")
if lock:
    lock.close()
sys.exit(code)
'''


@unittest.skipUnless(herdr_contract.AGENT_BIN.is_file(), "sibling herdr-agents checkout not found")
class SwitchLockContractTest(test_switch.SwitchCase):
    def setUp(self):
        super().setUp()
        for var in [v for v in os.environ if v.startswith("HERDR_")]:
            del os.environ[var]
        self.agents_state = self.tmp / "herdr-agents-state"
        self.agents_state.mkdir()
        os.environ.update(HERDR_AGENTS_STATE_DIR=str(self.agents_state),
                          HERDR_AGENTS_DATA_DIR=str(self.tmp / "herdr-agents-data"),
                          HERDR_AGENT_ROOT=str(self.tmp / "herdr-agents-root"),
                          HERDR_CONFIG_PATH=str(self.tmp / "herdr-config.toml"),
                          HERDR_AGENTS_PYTHON=sys.executable,
                          PYTHONDONTWRITEBYTECODE="1")

    def hold_lock(self):
        f = open(self.agents_state / "restore.lock", "w")
        self.addCleanup(f.close)
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f

    def assert_check_follows_the_lock(self, agent, busy_code):
        root = self.start_root()
        env = self.session_env(herdr=True, HERDR_AGENT=str(agent))
        lock = self.hold_lock()
        self.refused("personal", root.pid, f"herdr-agent switch-profile --check failed (exit {busy_code})",
                     "--check", env=env, retryable=True)
        lock.close()

        before = self.tree()
        data = self.switch_cli("personal", root.pid, "--check", env=env)
        self.hold_lock()
        self.assertEqual(data, {"ok": True, "target": "personal", "from": "work", "transport": "supervisor",
                                "subagents": 0})
        self.assertEqual(self.tree(), before, "a check changed files")
        self.assertFalse(switch.lock_path(SID).exists())
        self.assertFalse(switch.log_path(SID).exists(), "a check started a switch")
        self.assertEqual(self.events("sigterm"), [])
        self.assertIsNone(root.poll())

    def test_check_is_retryable_only_while_the_lock_is_held(self):
        self.assert_check_follows_the_lock(herdr_contract.AGENT_BIN, 8)

    @unittest.skipUnless(herdr_contract._git_has_commit(herdr_contract.OLD_COMMIT),
                         f"git or commit {herdr_contract.OLD_COMMIT} of herdr-agents not available")
    def test_old_cli_check_is_retryable_only_while_the_lock_is_held(self):
        dest = self.tmp / "old-cli"
        dest.mkdir()
        self.assert_check_follows_the_lock(herdr_contract._extract_old_cli(dest), 3)

    def test_checked_switch_survives_losing_the_lock_race(self):
        shim = self.fake / "lock-race-shim"
        shim.write_text(LOCK_RACE_SHIM.replace("@PYTHON@", sys.executable)
                        .replace("@REAL@", str(herdr_contract.AGENT_BIN)))
        shim.chmod(0o755)
        root = self.start_root()
        data = self.switch_cli("personal", root.pid, "--checked",
                               env=self.session_env(herdr=True, HERDR_AGENT=str(shim)))
        worker = switch.lock_holder(SID)
        self.assertIsNotNone(worker)
        self.workers.append(worker)
        self.assertIs(data["ok"], True)
        test_switch.wait_for(lambda: not switch.lock_path(SID).exists() and not test_switch.alive(worker),
                             timeout=30, what="worker exit")

        log = switch.log_path(SID).read_text()
        events = [e for e in self.events() if e["event"] in ("real-agent", "sigterm")]
        self.assertEqual([(e["event"], e.get("mode"), e.get("code"), e.get("marker")) for e in events],
                         [("real-agent", "check", 8, False), ("real-agent", "run", 8, False),
                          ("real-agent", "run", 0, True), ("sigterm", None, None, None)], log)
        self.assertEqual(events[-1]["pid"], root.pid)
        self.assertEqual(events[-1]["request"]["target"], "personal")
        recorded = [r["profile"] for r in sessions.read_map(sessions.map_path()) if r["session_id"] == SID]
        self.assertEqual(recorded[-1:], ["personal"], log)
        self.assertFalse((self.agents_state / "switching" / f"{SID}.json").exists(), log)


if __name__ == "__main__":
    unittest.main()
