import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from _base import ProfileCase

from claude_profiles import sessions, supervisor, switch

SID = "S1"
TIMEOUT = 40

FAKE_CLAUDE = r'''#!@PYTHON@
import json, os, signal, subprocess, sys, time

if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "loginExpiresAt": None}))
    sys.exit(0)
KEYS = ("CLAUDE_CONFIG_DIR", "CLAUDE_PROFILES_SUPERVISOR_PID", "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG")
events = os.environ["FAKE_EVENTS"]


def append(rec):
    with open(events, "a") as f:
        f.write(json.dumps(rec) + "\n")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


try:
    with open(events) as f:
        starts = [json.loads(l) for l in f if '"start"' in l]
except FileNotFoundError:
    starts = []
starts = [s for s in starts if s.get("event") == "start"]
run = len(starts)
with open(os.environ["FAKE_PLAN"]) as f:
    plan = json.load(f)
step = plan[min(run, len(plan) - 1)]
pid = os.getpid()
terms = []
signal.signal(signal.SIGTERM, lambda signum, frame: terms.append(time.time()))
prev = starts[-1]["pid"] if starts else None
append({"event": "start", "run": run, "pid": pid, "ppid": os.getppid(), "argv": sys.argv[1:],
        "cwd": os.getcwd(), "env": {k: os.environ.get(k) for k in KEYS}, "time": time.time(),
        "prev_alive": alive(prev) if prev else None})
if "switch" in step:
    time.sleep(0.4)
    r = subprocess.run(["claude-profile", "switch", step["switch"], "--session", "@SID@", "--pid", str(pid),
                        "--json"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    append({"event": "switch", "run": run, "pid": pid, "code": r.returncode, "stdout": r.stdout,
            "stderr": r.stderr})
if step.get("wait_term"):
    end = time.time() + 30
    while not terms and time.time() < end:
        time.sleep(0.05)
    append({"event": "exit", "run": run, "pid": pid, "sigterm": bool(terms), "time": time.time()})
    sys.exit(0 if terms else 9)
append({"event": "exit", "run": run, "pid": pid, "sigterm": bool(terms), "time": time.time()})
sys.exit(step.get("exit", 0))
'''

FAKE_HERDR_AGENT = r'''#!@PYTHON@
import json, os, sys

argv = sys.argv[1:]
kind = "ha-help" if "--help" in argv else "ha-release" if "--release" in argv else "herdr-agent"
with open(os.environ["FAKE_EVENTS"], "a") as f:
    f.write(json.dumps({"event": kind, "argv": argv}) + "\n")
if kind == "ha-help":
    print("usage: herdr-agent switch-profile --root ROOT [--hold-pid PID] [--working-timeout S] [--release]")
elif kind == "herdr-agent":
    print(json.dumps({"switched": [{"id": "agent-a1", "session_id": "sub-1"}], "skipped": [], "failed": [],
                      "untrusted": [], "live": ["agent-a1"]}))
'''


def alive(pid):
    return switch.pid_alive(pid)


def wait_for(cond, timeout=15.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


class SwitchFlowTests(ProfileCase):
    def setUp(self):
        super().setUp()
        for var in [k for k in os.environ if k.startswith("HERDR")] + [
                supervisor.SUPERVISOR_PID_ENV, supervisor.DISABLE_DIALOG_ENV, switch.JOB_ENV, "CLAUDE_PID"]:
            os.environ.pop(var, None)
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        for name, src in (("claude", FAKE_CLAUDE), ("herdr-agent", FAKE_HERDR_AGENT)):
            path = self.fake / name
            path.write_text(src.replace("@PYTHON@", sys.executable).replace("@SID@", SID))
            path.chmod(0o755)
        (self.fake / "python3").symlink_to(sys.executable)
        self.events_file = self.tmp / "events.jsonl"
        self.plan_file = self.tmp / "plan.json"
        os.environ.update({"PATH": f"{self.bin}:{self.fake}:/usr/bin:/bin", "FAKE_EVENTS": str(self.events_file),
                           "FAKE_PLAN": str(self.plan_file), switch.TERM_WAIT_ENV: "5",
                           switch.LOCK_WAIT_ENV: "5", "CLAUDE_PROFILES_SWITCH_FALLBACK_S": "0"})
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        self.work = self.home / ".claude-work"
        self.cwd = Path(os.path.realpath(self.tmp / "project"))
        self.cwd.mkdir()
        for claude_json in (self.home / ".claude.json", self.work / ".claude.json"):
            self.trust(claude_json, self.cwd)
        self.procs = []
        self.addCleanup(self._reap)

    def _reap(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait(5)
        left = []
        for pid in self.child_pids():
            end = time.monotonic() + 15
            while alive(pid) and time.monotonic() < end:
                time.sleep(0.05)
            if alive(pid):
                left.append(pid)
                os.kill(pid, signal.SIGKILL)
        self.assertEqual(left, [], "processes left running")

    def child_pids(self):
        pids = {r["pid"] for r in self.events() if "pid" in r}
        log = switch.log_path(SID)
        if log.exists():
            pids |= {int(m) for m in re.findall(r"\[(\d+)\]", log.read_text())}
        pids.discard(os.getpid())
        return sorted(pids)

    def trust(self, claude_json, path):
        data = json.loads(claude_json.read_text()) if claude_json.exists() else {}
        for key in {str(path), os.path.realpath(path)}:
            data.setdefault("projects", {})[key] = {"hasTrustDialogAccepted": True}
        claude_json.write_text(json.dumps(data))

    def events(self, kind=None, run=None):
        if not self.events_file.exists():
            return []
        rows = [json.loads(line) for line in self.events_file.read_text().splitlines()]
        return [r for r in rows if (kind is None or r["event"] == kind) and (run is None or r.get("run") == run)]

    def one(self, kind, run):
        rows = self.events(kind, run)
        self.assertEqual(len(rows), 1, f"{kind} events of run {run}: {self.events()}")
        return rows[0]

    def launch(self, argv, plan, env=None):
        self.plan_file.write_text(json.dumps(plan))
        p = subprocess.Popen(argv, cwd=str(self.cwd), env=dict(os.environ, **(env or {})), text=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             start_new_session=True)
        self.procs.append(p)
        try:
            out, err = p.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            out, err = p.communicate()
            self.fail(f"{argv[0]} did not exit in {TIMEOUT}s: {err} events={self.events()}")
        return p, p.returncode, err

    def run_switch(self, source, target, env=None):
        sessions.record(SID, source)
        plan = [{"switch": target, "wait_term": True}, {"exit": 7}]
        p, rc, err = self.launch([str(self.bin / f"{source}-claude"), "--model", "x", "-c", "hello"], plan, env)
        self.assertEqual(rc, 7, f"stderr={err} events={self.events()}")
        first, second = self.one("start", 0), self.one("start", 1)
        reply = self.one("switch", 0)
        self.assertEqual(reply["code"], 0, reply)
        data = json.loads(reply["stdout"])
        self.assertEqual(first["ppid"], p.pid)
        self.assertEqual(first["argv"], ["--model", "x", "-c", "hello"])
        self.assertEqual(first["env"][supervisor.SUPERVISOR_PID_ENV], str(p.pid))
        self.assertIsNone(first["env"][supervisor.DISABLE_DIALOG_ENV])
        exit0 = self.one("exit", 0)
        self.assertTrue(exit0["sigterm"], exit0)
        self.assertEqual(self.events("start", 2), [], "claude was relaunched more than once")
        self.assertIs(second["prev_alive"], False, "relaunched before the old claude exited")
        self.assertGreaterEqual(second["time"], exit0["time"], "relaunched before the old claude exited")
        self.assertEqual(second["ppid"], p.pid)
        self.assertEqual(second["cwd"], first["cwd"])
        self.assertEqual(second["argv"].count("--resume"), 1, second["argv"])
        self.assertEqual(second["argv"][:2], ["--resume", SID])
        self.assertEqual(second["env"][supervisor.SUPERVISOR_PID_ENV], str(p.pid))
        self.assertEqual(second["env"][supervisor.DISABLE_DIALOG_ENV], "1")
        self.assertIn(f"resuming session {SID} on profile {target}", err)
        self.assertFalse(supervisor.request_path(first["pid"]).exists())
        done = sorted(supervisor.done_dir().glob(f"{SID}-*.json"))
        self.assertEqual(len(done), 1, done)
        req = json.loads(done[0].read_text())
        self.assertEqual((req["session_id"], req["target"], req["from"]), (SID, target, source))
        self.assertNotIn("aborted", req)
        wait_for(lambda: not os.path.lexists(switch.lock_path(SID)), what="lock release")
        log = switch.log_path(SID).read_text()
        self.assertIn("SIGTERM", log)
        self.assertNotIn("SIGKILL", log)
        self.assertEqual(self.run_cli("of", SID)[0].strip(), target)
        return data, first, second, req

    def test_work_to_personal(self):
        data, first, second, req = self.run_switch("work", "personal")
        self.assertEqual(data, {"ok": True, "target": "personal", "from": "work", "transport": "supervisor",
                                "subagents": 0})
        self.assertEqual(first["env"]["CLAUDE_CONFIG_DIR"], str(self.work))
        self.assertEqual(second["argv"], ["--resume", SID, "--model", "x"])
        self.assertIsNone(second["env"]["CLAUDE_CONFIG_DIR"])
        self.assertEqual(req["config_dir"], "")
        self.assertEqual(req["prompt"], "")

    def test_personal_to_work(self):
        data, first, second, req = self.run_switch("personal", "work")
        self.assertEqual(data, {"ok": True, "target": "work", "from": "personal", "transport": "supervisor",
                                "subagents": 0})
        self.assertIsNone(first["env"]["CLAUDE_CONFIG_DIR"])
        self.assertEqual(second["argv"], ["--resume", SID, "--model", "x"])
        self.assertEqual(second["env"]["CLAUDE_CONFIG_DIR"], str(self.work))

    def test_switched_subagents_add_the_wait_prompt(self):
        env = {"HERDR_ENV": "1", "HERDR_AGENT": str(self.fake / "herdr-agent")}
        data, _, second, req = self.run_switch("work", "personal", env)
        self.assertEqual(data["transport"], "supervisor")
        self.assertEqual(data["subagents"], 1)
        prompt = switch.PROMPT_SUBAGENTS.format(target="personal")
        self.assertEqual(second["argv"], ["--resume", SID, "--model", "x", prompt])
        self.assertEqual(req["subagents"], {"switched": ["agent-a1"], "failed": []})
        calls = [r["argv"] for r in self.events("herdr-agent")]
        self.assertEqual(len(calls), 2, calls)
        self.assertIn("--check", calls[0])
        self.assertNotIn("--check", calls[1])
        self.assertEqual(calls[1][:5], ["switch-profile", "--root", SID, "--config-dir", ""])
        self.assertEqual(calls[1][calls[1].index("--working-timeout") + 1], "300")
        self.assertNotEqual(calls[1][calls[1].index("--hold-pid") + 1], str(os.getpid()))
        self.assertEqual([r["argv"] for r in self.events("ha-release")],
                         [["switch-profile", "--root", SID, "--release"]])

    def test_refused_without_launcher(self):
        sessions.record(SID, "work")
        before = sessions.map_path().read_text()
        env = {"CLAUDE_CONFIG_DIR": str(self.work)}
        _, rc, err = self.launch([str(self.fake / "claude"), "--model", "x"], [{"switch": "personal", "exit": 0}],
                                 env)
        self.assertEqual(rc, 0, err)
        reply = self.one("switch", 0)
        self.assertEqual(reply["code"], 3, reply)
        data = json.loads(reply["stdout"])
        self.assertIs(data["ok"], False)
        self.assertIn("Start the session with work-claude", data["error"])
        self.assertEqual(self.events("start", 1), [])
        switch_dir = supervisor.switch_dir()
        self.assertEqual(sorted(switch_dir.rglob("*")) if switch_dir.exists() else [], [])
        self.assertEqual(sessions.map_path().read_text(), before)
