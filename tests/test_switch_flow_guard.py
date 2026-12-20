import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from _base import ProfileCase

from claude_profiles import rotation, sessions, supervisor, switch

SID = "S1"
TIMEOUT = 40

FAKE_CLAUDE = r'''#!@PYTHON@
import json, os, signal, subprocess, sys, time

events = os.environ["FAKE_EVENTS"]


def append(rec):
    with open(events, "a") as f:
        f.write(json.dumps(rec) + "\n")


if sys.argv[1:3] == ["auth", "status"]:
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "")
    spec = json.loads(os.environ.get("FAKE_AUTH") or "{}").get(cfg, {})
    append({"event": "auth", "config_dir": cfg, "argv": sys.argv[1:]})
    print(json.dumps({"loggedIn": spec.get("loggedIn", True), "loginExpiresAt": spec.get("loginExpiresAt")}))
    sys.exit(spec.get("code", 0))
KEYS = ("CLAUDE_CONFIG_DIR", "CLAUDE_PROFILES_SUPERVISOR_PID", "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG")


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
req_file = os.path.join(os.environ["FAKE_SWITCH_DIR"], f"{os.getpid()}.json")
req_seen = None


def req_mtime():
    try:
        return os.stat(req_file).st_mtime
    except OSError:
        return None


def on_term(signum, frame):
    global req_seen
    terms.append(time.time())
    if req_seen is None:
        req_seen = req_mtime()


signal.signal(signal.SIGTERM, on_term)
prev = starts[-1]["pid"] if starts else None
append({"event": "start", "run": run, "pid": pid, "ppid": os.getppid(), "argv": sys.argv[1:],
        "cwd": os.getcwd(), "env": {k: os.environ.get(k) for k in KEYS}, "time": time.time(),
        "prev_alive": alive(prev) if prev else None})
if "switch" in step:
    time.sleep(0.4)
    cmd = ["claude-profile", "switch", step["switch"], "--session", "@SID@", "--pid", str(pid), "--json"]
    if step.get("rotation"):
        cmd.append("--rotation")
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    append({"event": "switch", "run": run, "pid": pid, "code": r.returncode, "stdout": r.stdout,
            "stderr": r.stderr})
if step.get("wait_term"):
    end = time.time() + 30
    while not terms and time.time() < end:
        if req_seen is None:
            req_seen = req_mtime()
        time.sleep(0.02)
    if req_seen is None:
        req_seen = req_mtime()
    append({"event": "exit", "run": run, "pid": pid, "sigterm": bool(terms), "term_time": terms[0] if terms else None,
            "req_seen": req_seen, "time": time.time()})
    sys.exit(0 if terms else 9)
if step.get("linger"):
    end = time.time() + step["linger"]
    while time.time() < end:
        time.sleep(0.05)
if step.get("sleep"):
    time.sleep(step["sleep"])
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
    if os.environ.get("FAKE_HERDR_HELP") == "old":
        print("usage: herdr-agent switch-profile --root ROOT --config-dir DIR [--target-name N] [--check] [--json]")
    else:
        print("usage: herdr-agent switch-profile --root ROOT [--hold-pid PID] [--working-timeout S] [--release]")
elif kind == "herdr-agent":
    default = {"switched": [{"id": "agent-a1", "session_id": "sub-1"}], "skipped": [], "failed": [],
               "untrusted": [], "live": ["agent-a1"]}
    raw = os.environ.get("FAKE_HERDR_REPLY")
    print(json.dumps(json.loads(raw) if raw else default))
'''

FAKE_HERDR = r'''#!@PYTHON@
import json, os, sys, time

argv = sys.argv[1:]
now = time.time()
rec = {"event": "herdr", "argv": argv, "time": now}
if argv[:2] == ["pane", "get"]:
    t0_file = os.environ["FAKE_PANE_T0"]
    try:
        with open(t0_file) as f:
            t0 = float(f.read())
    except (OSError, ValueError):
        t0 = now
        with open(t0_file, "w") as f:
            f.write(repr(t0))
    elapsed, status = now - t0, None
    for name, duration in json.loads(os.environ.get("FAKE_PANE") or '[["idle", null]]'):
        status = name
        if duration is None or elapsed < duration:
            break
        elapsed -= duration
    rec.update(event="pane-get", status=status)
    print(json.dumps({"result": {"pane": {"pane_id": argv[2], "agent_status": status}}}))
with open(os.environ["FAKE_EVENTS"], "a") as f:
    f.write(json.dumps(rec) + "\n")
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


class SwitchFlowGuardTests(ProfileCase):
    def setUp(self):
        super().setUp()
        for var in [k for k in os.environ if k.startswith("HERDR")] + [
                supervisor.SUPERVISOR_PID_ENV, supervisor.DISABLE_DIALOG_ENV, switch.JOB_ENV, "CLAUDE_PID",
                "FAKE_AUTH", "FAKE_HERDR_REPLY", "FAKE_HERDR_HELP", "FAKE_PANE", *switch.AUTH_ENV_VARS]:
            os.environ.pop(var, None)
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        for name, src in (("claude", FAKE_CLAUDE), ("herdr-agent", FAKE_HERDR_AGENT), ("herdr", FAKE_HERDR)):
            path = self.fake / name
            path.write_text(src.replace("@PYTHON@", sys.executable).replace("@SID@", SID))
            path.chmod(0o755)
        (self.fake / "python3").symlink_to(sys.executable)
        self.events_file = self.tmp / "events.jsonl"
        self.plan_file = self.tmp / "plan.json"
        os.environ.update({"PATH": f"{self.bin}:{self.fake}:/usr/bin:/bin", "FAKE_EVENTS": str(self.events_file),
                           "FAKE_PLAN": str(self.plan_file), "FAKE_SWITCH_DIR": str(supervisor.switch_dir()),
                           "FAKE_PANE_T0": str(self.tmp / "pane-t0"), switch.TERM_WAIT_ENV: "5",
                           switch.LOCK_WAIT_ENV: "5", supervisor.FALLBACK_ENV: "0"})
        os.environ.pop(switch.auth.CLAUDE_BIN_ENV, None)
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

    def start_session(self, source, plan, env=None):
        sessions.record(SID, source)
        return self.launch([str(self.bin / f"{source}-claude"), "--model", "x", "hello"], plan, env)

    def wait_unlocked(self):
        wait_for(lambda: not os.path.lexists(switch.lock_path(SID)), what="lock release")

    def log_text(self):
        path = switch.log_path(SID)
        return path.read_text() if path.exists() else ""

    def herdr_env(self, **extra):
        return {"HERDR_ENV": "1", "HERDR_AGENT": str(self.fake / "herdr-agent"), **extra}

    def bind(self):
        rotation.save_binding(rotation.new_binding(SID, ["work", "personal"]))

    def switched_ok(self):
        reply = self.one("switch", 0)
        self.assertEqual(reply["code"], 0, reply)
        exit0 = self.one("exit", 0)
        self.assertTrue(exit0["sigterm"], exit0)
        return exit0

    def herdr_switch_calls(self):
        return [r["argv"] for r in self.events("herdr-agent") if "--check" not in r["argv"]]

    def test_not_logged_in_target_is_refused_before_any_kill(self):
        auth = {str(self.work): {"code": 1, "loggedIn": False}}
        env = self.herdr_env(FAKE_AUTH=json.dumps(auth))
        _, rc, err = self.start_session("personal", [{"switch": "work", "linger": 1.5, "exit": 0}], env)
        self.assertEqual(rc, 0, err)
        reply = self.one("switch", 0)
        self.assertNotEqual(reply["code"], 0, reply)
        data = json.loads(reply["stdout"])
        self.assertIs(data["ok"], False)
        self.assertIn("profile work is not logged in", data["error"])
        self.assertIn("run work-claude once and log in", data["error"])
        self.assertEqual([r["config_dir"] for r in self.events("auth")], [str(self.work)])
        self.assertFalse(self.one("exit", 0)["sigterm"])
        self.assertEqual(self.events("start", 1), [], "claude was relaunched")
        self.assertEqual(self.herdr_switch_calls(), [])
        self.assertEqual(self.events("herdr-agent"), [], "herdr-agent --check ran before the login check")
        self.assertFalse(switch.log_path(SID).exists(), "a switch worker was started")
        self.assertEqual(self.run_cli("of", SID)[0].strip(), "personal")

    def test_early_failure_after_switch_falls_back_to_previous_profile(self):
        self.bind()
        plan = [{"switch": "personal", "wait_term": True}, {"exit": 1}, {"exit": 0}]
        p, rc, err = self.start_session("work", plan, {supervisor.FALLBACK_ENV: "30"})
        self.assertEqual(rc, 0, f"stderr={err} events={self.events()}")
        self.switched_ok()
        starts = self.events("start")
        self.assertEqual(len(starts), 3, starts)
        second, third = starts[1], starts[2]
        self.assertIsNone(second["env"]["CLAUDE_CONFIG_DIR"])
        self.assertEqual(third["argv"], ["--resume", SID, "--model", "x"])
        self.assertEqual(third["env"]["CLAUDE_CONFIG_DIR"], str(self.work))
        self.assertEqual(third["env"][supervisor.SUPERVISOR_PID_ENV], str(p.pid))
        self.assertEqual(third["ppid"], p.pid)
        self.wait_unlocked()
        self.assertEqual(self.run_cli("of", SID)[0].strip(), "work")
        self.assertEqual(rotation.load_binding(SID)["last_target"], "work")
        log = self.log_text()
        self.assertIn("supervisor fallback", log)
        self.assertIn("previous profile work", log)
        self.assertIn("resuming session S1 on the previous profile work", err)
        self.assertEqual(err.count("previous profile"), 1, err)

    def test_second_early_failure_after_fallback_does_not_fall_back_again(self):
        self.bind()
        plan = [{"switch": "personal", "wait_term": True}, {"exit": 3}, {"exit": 4}, {"exit": 0}]
        _, rc, err = self.start_session("work", plan, {supervisor.FALLBACK_ENV: "30"})
        self.assertEqual(rc, 4, f"stderr={err} events={self.events()}")
        self.switched_ok()
        starts = self.events("start")
        self.assertEqual(len(starts), 3, starts)
        self.assertEqual(self.events("start", 3), [])
        self.assertEqual(err.count("previous profile"), 1, err)
        self.assertEqual(self.log_text().count("supervisor fallback"), 1, self.log_text())
        self.wait_unlocked()

    def test_late_failure_after_switch_does_not_fall_back(self):
        self.bind()
        plan = [{"switch": "personal", "wait_term": True}, {"sleep": 1.5, "exit": 1}, {"exit": 0}]
        _, rc, err = self.start_session("work", plan, {supervisor.FALLBACK_ENV: "1"})
        self.assertEqual(rc, 1, f"stderr={err} events={self.events()}")
        self.switched_ok()
        self.assertEqual(len(self.events("start")), 2, self.events("start"))
        self.wait_unlocked()
        self.assertEqual(self.run_cli("of", SID)[0].strip(), "personal")
        self.assertEqual(rotation.load_binding(SID)["last_target"], "personal")
        self.assertNotIn("previous profile", err)
        self.assertNotIn("supervisor fallback", self.log_text())

    def test_prompt_names_fallback_and_dead_sub_agents(self):
        reply = {"switched": [], "skipped": [], "untrusted": [], "live": ["a2"],
                 "failed": [{"id": "a2", "fallback": "previous profile"}, {"id": "a3", "dead": True}]}
        env = self.herdr_env(FAKE_HERDR_REPLY=json.dumps(reply))
        plan = [{"switch": "personal", "wait_term": True}, {"exit": 0}]
        _, rc, err = self.start_session("work", plan, env)
        self.assertEqual(rc, 0, f"stderr={err} events={self.events()}")
        self.switched_ok()
        prompt = self.one("start", 1)["argv"][-1]
        fallback = switch.PROMPT_FALLBACK.format(ids="a2")
        dead = switch.PROMPT_DEAD.format(ids="a3")
        self.assertTrue(prompt.startswith(switch.PROMPT_SUBAGENTS.format(target="personal")), prompt)
        self.assertIn(fallback, prompt)
        self.assertIn(dead, prompt)
        self.assertNotIn("a3", fallback)
        self.assertNotIn("a2", dead)
        self.assertEqual(prompt, " ".join([switch.PROMPT_SUBAGENTS.format(target="personal"), fallback, dead]))
        self.assertEqual(self.events("start", 2), [])

    def _hold_run(self, rotation_mode, env_extra=None):
        plan = [{"switch": "personal", "wait_term": True, "rotation": rotation_mode}, {"exit": 0}]
        _, rc, err = self.start_session("work", plan, self.herdr_env(**(env_extra or {})))
        self.assertEqual(rc, 0, f"stderr={err} events={self.events()}")
        self.switched_ok()
        self.wait_unlocked()
        calls = self.herdr_switch_calls()
        self.assertEqual(len(calls), 1, calls)
        return calls[0]

    def worker_pid(self):
        m = re.search(r"\[(\d+)\] sub-agents:", self.log_text())
        self.assertIsNotNone(m, self.log_text())
        return m.group(1)

    def assert_released_after_restart(self):
        rows = self.events()
        releases = [i for i, r in enumerate(rows) if r["event"] == "ha-release"]
        self.assertEqual([rows[i]["argv"] for i in releases], [["switch-profile", "--root", SID, "--release"]])
        exit0 = next(i for i, r in enumerate(rows) if r["event"] == "exit" and r["run"] == 0)
        self.assertGreater(releases[0], exit0, "the tree marker was released before the root restart")

    def test_rotation_switch_waits_30s_and_holds_the_tree(self):
        call = self._hold_run(True)
        self.assertEqual(call[call.index("--working-timeout") + 1], "30")
        self.assertEqual(call[call.index("--hold-pid") + 1], self.worker_pid())
        self.assert_released_after_restart()

    def test_manual_switch_waits_300s_and_holds_the_tree(self):
        call = self._hold_run(False)
        self.assertEqual(call[call.index("--working-timeout") + 1], "300")
        self.assertEqual(call[call.index("--hold-pid") + 1], self.worker_pid())
        self.assert_released_after_restart()

    def test_old_herdr_agent_gets_no_new_flags_and_live_from_switched_and_failed(self):
        reply = {"switched": [{"id": "agent-a1", "session_id": "sub-1"}], "skipped": [], "untrusted": [],
                 "failed": [{"id": "b2"}]}
        call = self._hold_run(True, {"FAKE_HERDR_HELP": "old", "FAKE_HERDR_REPLY": json.dumps(reply)})
        for flag in ("--hold-pid", "--working-timeout", "--release"):
            self.assertNotIn(flag, call)
        self.assertEqual(self.events("ha-release"), [])
        self.assertIn("does not support --hold-pid", self.log_text())
        self.assertEqual(self.one("start", 1)["argv"][-1], switch.PROMPT_SUBAGENTS.format(target="personal"))
        self.assertIn("live ['agent-a1', 'b2']", self.log_text())

    def _pane_run(self, pane_states, pane_id="%7"):
        extra = {"FAKE_PANE": json.dumps(pane_states)}
        if pane_id:
            extra["HERDR_PANE_ID"] = pane_id
        plan = [{"switch": "personal", "wait_term": True}, {"exit": 0}]
        _, rc, err = self.start_session("work", plan, self.herdr_env(**extra))
        self.assertEqual(rc, 0, f"stderr={err} events={self.events()}")
        exit0 = self.switched_ok()
        self.wait_unlocked()
        return exit0, self.events("pane-get")

    def test_supervisor_waits_for_the_working_root_turn(self):
        exit0, gets = self._pane_run([["working", 1.0], ["idle", None]])
        self.assertEqual({tuple(g["argv"]) for g in gets}, {("pane", "get", "%7")})
        self.assertEqual(gets[0]["status"], "working")
        idle = [g["time"] for g in gets if g["status"] == "idle"]
        self.assertTrue(idle, gets)
        self.assertIsNotNone(exit0["req_seen"], exit0)
        self.assertGreaterEqual(exit0["req_seen"], idle[0], "the request file was written before the turn ended")
        self.assertGreaterEqual(exit0["term_time"], idle[0], "SIGTERM came before the turn ended")
        self.assertGreaterEqual(idle[0] - gets[0]["time"], 0.9)
        log = self.log_text()
        self.assertIn("root pane %7 is working", log)
        self.assertIn("root pane %7 is idle; the root turn ended", log)

    def test_supervisor_does_not_wait_for_a_blocked_root(self):
        exit0, gets = self._pane_run([["blocked", None]])
        self.assertEqual([g["status"] for g in gets], ["blocked"])
        self.assertNotIn("is working", self.log_text())
        self.assertLess(exit0["term_time"] - gets[0]["time"], 5)

    def test_supervisor_without_pane_id_does_not_wait_and_logs_it(self):
        _, gets = self._pane_run([["working", None]], pane_id="")
        self.assertEqual(gets, [])
        self.assertIn("the root pane is unknown", self.log_text())
