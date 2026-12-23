import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest
import datetime as dt
from contextlib import redirect_stderr
from unittest import mock
from pathlib import Path

from _base import BIN, ProfileCase

from claude_profiles import auth, rotation, sessions, supervisor, switch
from claude_profiles.config import load

SID = "f1a3b623-f4b4-4437-bc2f-597e8cdebc69"
HERDR_VARS = ("HERDR_ENV", "HERDR_AGENT", "HERDR_PANE_ID", "HERDR_AGENT_ID", "HERDR_SOCKET",
              supervisor.SUPERVISOR_PID_ENV, supervisor.DISABLE_DIALOG_ENV, switch.JOB_ENV)

FAKE_ROOT = r'''#!@PYTHON@
import json, os, signal, sys, time

if sys.argv[1:3] == ["auth", "status"]:
    reply = json.loads(os.environ.get("FAKE_AUTH") or "{}").get(os.environ.get("CLAUDE_CONFIG_DIR", ""), {})
    print(json.dumps({"loggedIn": reply.get("loggedIn", True), "loginExpiresAt": reply.get("loginExpiresAt")}))
    sys.exit(reply.get("code", 0))
pid = os.getpid()
ignore = int(os.environ.get("FAKE_ROOT_IGNORE", "0"))
seen = []


def append(rec):
    with open(os.environ["FAKE_EVENTS"], "a") as f:
        f.write(json.dumps(rec) + "\n")


def on_term(signum, frame):
    seen.append(signum)
    req = os.path.join(os.environ["FAKE_STATE"], "switch", "%d.json" % pid)
    try:
        with open(req) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None
    append({"event": "sigterm", "pid": pid, "request": data})
    if len(seen) > ignore:
        sys.exit(0)


signal.signal(signal.SIGTERM, on_term)
append({"event": "root-start", "pid": pid})
end = time.time() + 60
while time.time() < end:
    time.sleep(0.05)
sys.exit(9)
'''

FAKE_HERDR_AGENT = r'''#!@PYTHON@
import json, os, sys, time

argv = sys.argv[1:]
if "--help" in argv or "--release" in argv:
    kind = "ha-help" if "--help" in argv else "ha-release"
    with open(os.environ["FAKE_EVENTS"], "a") as f:
        f.write(json.dumps({"event": kind, "argv": argv}) + "\n")
    if kind == "ha-help":
        print("usage: herdr-agent switch-profile --root ROOT [--config-dir DIR]"
              + ("" if os.environ.get("FAKE_HA_OLD") else " [--hold-pid PID] [--working-timeout S] [--release]"))
    sys.exit(0)
mode = "check" if "--check" in argv else "run"
with open(os.environ["FAKE_HA_PLAN"]) as f:
    plan = json.load(f)
step = plan.get(mode, {})
if isinstance(step, list):
    steps, step = step, step[0]
    if len(steps) > 1:
        plan[mode] = steps[1:]
        with open(os.environ["FAKE_HA_PLAN"], "w") as f:
            json.dump(plan, f)
d = os.path.join(os.environ["FAKE_STATE"], "switch")
requests = sorted(n for n in os.listdir(d) if n.endswith(".json")) if os.path.isdir(d) else []
with open(os.environ["FAKE_EVENTS"], "a") as f:
    f.write(json.dumps({"event": "herdr-agent", "mode": mode, "argv": argv, "requests": requests,
                        "config_dir": os.environ.get("CLAUDE_CONFIG_DIR")}) + "\n")
time.sleep(step.get("sleep", 0))
out = step.get("raw")
if out is None:
    data = {"switched": [], "skipped": [], "failed": [], "untrusted": []}
    data.update(step.get("data", {}))
    out = json.dumps(data)
sys.stdout.write(out)
sys.exit(step.get("code", 0))
'''

FAKE_HERDR = r'''#!@PYTHON@
import json, os, sys

argv = sys.argv[1:]
with open(os.environ["FAKE_EVENTS"], "a") as f:
    f.write(json.dumps({"event": "herdr", "argv": argv}) + "\n")
path = os.environ["FAKE_HERDR_STATE"]
try:
    with open(path) as f:
        state = json.load(f)
except (OSError, ValueError):
    state = {}
if argv[:2] == ["pane", "get"]:
    statuses = state.get("panes", {}).get(argv[2])
    if not statuses:
        print(json.dumps({"error": {"code": "pane_not_found", "message": "pane not found"}}), file=sys.stderr)
        sys.exit(1)
    status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
    with open(path, "w") as f:
        json.dump(state, f)
    print(json.dumps({"id": "cli:pane:get", "result": {"pane": {"pane_id": argv[2], "agent_status": status},
                                                       "type": "pane_info"}}))
elif argv[:2] == ["pane", "run"] and state.get("run_fail", 0) > 0:
    state["run_fail"] -= 1
    with open(path, "w") as f:
        json.dump(state, f)
    print("pane run failed", file=sys.stderr)
    sys.exit(1)
'''


def alive(pid):
    return switch.pid_alive(pid)


def wait_for(cond, timeout=10.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


class SwitchCase(ProfileCase):
    def setUp(self):
        super().setUp()
        for var in HERDR_VARS:
            os.environ.pop(var, None)
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        for name, src in (("claude", FAKE_ROOT), ("herdr-agent", FAKE_HERDR_AGENT), ("herdr", FAKE_HERDR)):
            path = self.fake / name
            path.write_text(src.replace("@PYTHON@", sys.executable))
            path.chmod(0o755)
        self.events_file = self.tmp / "events.jsonl"
        self.ha_plan = self.tmp / "ha-plan.json"
        self.ha_plan.write_text("{}")
        self.herdr_state = self.tmp / "herdr-state.json"
        for var in switch.AUTH_ENV_VARS + ("FAKE_AUTH", "FAKE_HA_OLD"):
            os.environ.pop(var, None)
        os.environ.update({"FAKE_EVENTS": str(self.events_file), "FAKE_HA_PLAN": str(self.ha_plan),
                           "FAKE_STATE": str(self.state), "FAKE_HERDR_STATE": str(self.herdr_state),
                           auth.CLAUDE_BIN_ENV: str(self.fake / "claude"), switch.TERM_WAIT_ENV: "5",
                           switch.LOCK_WAIT_ENV: "5"})
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        self.work = self.home / ".claude-work"
        self.cwd = Path(os.path.realpath(self.tmp / "project"))
        self.cwd.mkdir()
        self.trust(self.home / ".claude.json", self.cwd)
        self.trust(self.work / ".claude.json", self.cwd)
        self.roots = []
        self.workers = []
        self.addCleanup(self._reap)

    def _reap(self):
        left = []
        for pid in self.workers:
            end = time.monotonic() + 15
            while alive(pid) and time.monotonic() < end:
                time.sleep(0.05)
            if alive(pid):
                left.append(pid)
                os.kill(pid, signal.SIGKILL)
        for p in self.roots:
            if p.poll() is None:
                p.kill()
            p.wait(5)
        self.assertEqual(left, [], "switch workers left running")
        self.assertEqual([p.pid for p in self.roots if alive(p.pid)], [], "fake roots left running")

    def trust(self, claude_json, path, value=True):
        data = json.loads(claude_json.read_text()) if claude_json.exists() else {}
        data.setdefault("projects", {})[str(path)] = {"hasTrustDialogAccepted": value}
        claude_json.write_text(json.dumps(data))

    def events(self, kind=None):
        if not self.events_file.exists():
            return []
        rows = [json.loads(line) for line in self.events_file.read_text().splitlines()]
        return [r for r in rows if kind is None or r["event"] == kind]

    def plan(self, **steps):
        self.ha_plan.write_text(json.dumps(steps))

    def start_root(self, *args, cwd=None, env=None):
        n = len(self.events("root-start"))
        p = subprocess.Popen([str(self.fake / "claude"), *args], cwd=str(cwd or self.cwd),
                             env=dict(os.environ, **(env or {})), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.roots.append(p)
        wait_for(lambda: len(self.events("root-start")) > n, what="fake root start")
        return p

    def session_env(self, profile="work", supervised=True, herdr=False, **extra):
        env = {}
        if profile == "work":
            env["CLAUDE_CONFIG_DIR"] = str(self.work)
        if supervised:
            env[supervisor.SUPERVISOR_PID_ENV] = str(os.getpid())
        if herdr:
            env.update(HERDR_ENV="1", HERDR_AGENT=str(self.fake / "herdr-agent"),
                       PATH=f"{self.bin}:{self.fake}:/usr/bin:/bin")
        env.update(extra)
        return env

    def use_env(self, env):
        for var in ("CLAUDE_CONFIG_DIR", *HERDR_VARS):
            os.environ.pop(var, None)
        os.environ.update(env)

    def switch_cli(self, target, pid, *extra, code=0, env=None):
        self.use_env(env if env is not None else self.session_env())
        out, err = self.run_cli("switch", target, "--session", SID, "--pid", str(pid), *extra, "--json",
                                code=code)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1, out)
        data = json.loads(lines[0])
        self.assertEqual(set(data) - {"error", "warnings", "retryable"},
                         {"ok", "target", "from", "transport", "subagents"})
        self.assertEqual("retryable" in data, not data["ok"])
        return data

    def herdr_set(self, **state):
        self.herdr_state.write_text(json.dumps(state))

    def herdr_calls(self, *prefix):
        return [e["argv"] for e in self.events("herdr") if e["argv"][:len(prefix)] == list(prefix)]

    def tree(self):
        out = {}
        for root, dirs, files in os.walk(self.home):
            for name in dirs + files:
                p = Path(root) / name
                st = os.lstat(p)
                out[str(p)] = (st.st_mode, st.st_size, st.st_mtime_ns,
                               os.readlink(p) if os.path.islink(p) else None)
        return out

    def refused(self, target, pid, fragment, *extra, env=None, code=3, retryable=False):
        before = self.tree()
        data = self.switch_cli(target, pid, *extra, code=code, env=env)
        self.assertIs(data["ok"], False)
        self.assertIs(data["retryable"], retryable)
        self.assertIn(fragment, data["error"])
        self.assertEqual(data["target"], target)
        self.assertEqual(self.tree(), before, "a refused switch changed files")
        self.assertEqual(self.events("sigterm"), [])
        return data


class PrecheckTests(SwitchCase):
    def test_same_profile(self):
        root = self.start_root()
        data = self.refused("work", root.pid, "already on profile work")
        self.assertEqual(data["from"], "work")

    def test_unknown_profile(self):
        root = self.start_root()
        self.refused("nope", root.pid, "no profile nope")

    def test_untrusted_cwd(self):
        other = Path(os.path.realpath(self.tmp / "elsewhere"))
        other.mkdir()
        root = self.start_root(cwd=other)
        self.refused("personal", root.pid, f"{other} is not trusted in profile personal")

    def test_lock_busy(self):
        root = self.start_root()
        path = switch.lock_path(SID)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": os.getpid()}))
        self.refused("personal", root.pid, "already running", retryable=True)
        self.assertEqual(json.loads(path.read_text()), {"pid": os.getpid()})

    def test_no_transport(self):
        root = self.start_root()
        data = self.refused("personal", root.pid, "Start the session with work-claude to use /switch-profile.",
                            env=self.session_env(supervised=False))
        self.assertEqual(data["transport"], "")

    def test_supervisor_env_that_is_not_the_parent(self):
        root = self.start_root()
        self.refused("personal", root.pid, "Start the session with work-claude",
                     env=self.session_env(**{supervisor.SUPERVISOR_PID_ENV: "1"}))

    def test_herdr_without_pane_or_binary_is_no_transport(self):
        root = self.start_root()
        self.refused("personal", root.pid, "Start the session with",
                     env=self.session_env(supervised=False, herdr=True))

    def test_dead_pid(self):
        root = self.start_root()
        root.kill()
        root.wait(5)
        self.refused("personal", root.pid, "is not running")

    def test_herdr_agent_check_refuses(self):
        root = self.start_root()
        self.plan(check={"code": 3, "data": {"untrusted": ["/x/agent cwd"]}})
        self.refused("personal", root.pid, "sub-agent folders are not trusted in profile personal: /x/agent cwd",
                     env=self.session_env(herdr=True))
        [ev] = self.events("herdr-agent")
        self.assertEqual(ev["argv"], ["switch-profile", "--root", SID, "--config-dir", "", "--target-name",
                                      "personal", "--check", "--json"])

    def test_busy_herdr_agent_is_retryable_and_untrusted_is_not(self):
        root = self.start_root()
        env = self.session_env(herdr=True)
        for code in (8, 3):
            with self.subTest(code=code):
                self.plan(check={"code": code, "data": {"error": "another switch-profile is running"}})
                data = self.refused("personal", root.pid, "another switch-profile is running", env=env,
                                    retryable=True)
                self.assertTrue(data["error"].startswith(f"herdr-agent switch-profile --check failed (exit {code})"))
                self.refused("personal", root.pid, "another switch-profile is running", "--check", env=env,
                             retryable=True)
                self.plan(check={"code": code, "data": {"untrusted": ["/x/agent"], "error": "not trusted"}})
                for extra in ((), ("--check",), ("--checked",)):
                    self.refused("personal", root.pid, "sub-agent folders are not trusted", *extra, env=env)
        self.assertEqual({e["mode"] for e in self.events("herdr-agent")}, {"check"})

    def test_lost_race_for_the_own_lock_is_retryable(self):
        root = self.start_root()
        with mock.patch.object(switch, "acquire_lock", return_value=False):
            self.refused("personal", root.pid, "already running", retryable=True)

    def test_checked_accepts_only_a_busy_herdr_agent(self):
        root = self.start_root()
        env = self.session_env(herdr=True)
        self.plan(check={"code": 2, "data": {"error": "boom"}})
        self.refused("personal", root.pid, "--check failed (exit 2): boom", "--checked", env=env)
        self.refused("work", root.pid, "already on profile work", "--checked", env=env)

    def test_check_changes_nothing_and_starts_no_worker(self):
        rotation.save_binding(rotation.new_binding(SID, ["work", "personal"]))
        child = self.cwd / "pkg"
        child.mkdir()
        (child / ".mcp.json").write_text("{}")
        root = self.start_root(cwd=child)
        self.plan(check={"data": {"switched": [{"id": "a1", "session_id": "x"}]}})
        before = self.tree()
        with mock.patch.object(switch.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            data = self.switch_cli("personal", root.pid, "--check", env=self.session_env(herdr=True))
            out, _ = self.run_cli("switch", "personal", "--session", SID, "--pid", str(root.pid), "--check")
        self.assertEqual(data, {"ok": True, "target": "personal", "from": "work", "transport": "supervisor",
                                "subagents": 1})
        self.assertTrue(out.startswith(f"can switch session {SID} from work to personal"), out)
        self.assertEqual(self.tree(), before)
        self.assertFalse(switch.lock_path(SID).exists())
        self.assertFalse([c for c in popen.call_args_list if "switch-worker" in c.args[0]])
        self.assertEqual([e["mode"] for e in self.events("herdr-agent")], ["check", "check"])
        self.assertIsNone(root.poll())

    def test_check_with_checked_is_a_usage_error(self):
        _, err = self.run_cli("switch", "personal", "--check", "--checked", code=2)
        self.assertIn("not allowed with argument", err)

    def test_herdr_agent_check_failure(self):
        root = self.start_root()
        self.plan(check={"code": 2, "raw": "usage: herdr-agent ..."})
        self.refused("personal", root.pid, "herdr-agent switch-profile --check failed (exit 2)",
                     env=self.session_env(herdr=True))

    def test_not_logged_in_target_is_refused_before_any_kill(self):
        root = self.start_root()
        soon = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=2)).isoformat()
        for reply, detail in (({"code": 1, "loggedIn": False}, "loggedIn is false"),
                              ({"loggedIn": False}, "loggedIn is false"),
                              ({"loggedIn": True, "loginExpiresAt": soon}, "the login expires at")):
            with self.subTest(reply=reply):
                self.events_file.unlink(missing_ok=True)
                os.environ["FAKE_AUTH"] = json.dumps({"": reply})
                data = self.refused("personal", root.pid, "profile personal is not logged in (",
                                    env=self.session_env(herdr=True))
                self.assertIn(detail, data["error"])
                self.assertTrue(data["error"].endswith("); run personal-claude once and log in"), data["error"])
                self.assertEqual(self.events("herdr-agent"), [], "herdr-agent --check ran before the login check")
                self.assertIsNone(root.poll())

    def test_login_is_checked_on_the_target_config_dir(self):
        root = self.start_root()
        os.environ["FAKE_AUTH"] = json.dumps({"": {"code": 1, "loggedIn": False}})
        env = self.session_env(profile="personal")
        self.use_env(env)
        job = switch.precheck("work", SID, str(root.pid), False, dict(os.environ))
        self.assertEqual(job["config_dir"], str(self.work))
        os.environ["FAKE_AUTH"] = json.dumps({str(self.work): {"code": 1, "loggedIn": False}})
        self.refused("work", root.pid, "profile work is not logged in", env=env)

    def test_existing_refusals_keep_their_reason_when_not_logged_in(self):
        os.environ["FAKE_AUTH"] = json.dumps({"": {"code": 1, "loggedIn": False}})
        root = self.start_root()
        self.refused("work", root.pid, "already on profile work")
        self.refused("nope", root.pid, "no profile nope")
        self.refused("personal", root.pid, "Start the session with work-claude to use /switch-profile.",
                     env=self.session_env(supervised=False))
        path = switch.lock_path(SID)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": os.getpid()}))
        self.refused("personal", root.pid, "already running", retryable=True)
        path.unlink()
        other = Path(os.path.realpath(self.tmp / "elsewhere"))
        other.mkdir()
        self.refused("personal", self.start_root(cwd=other).pid, f"{other} is not trusted in profile personal")
        root.kill()
        root.wait(5)
        self.refused("personal", root.pid, "is not running")

    def test_target_without_shared_projects_is_refused(self):
        root = self.start_root()
        link = self.work / "projects"
        self.assertTrue(link.is_symlink())
        link.unlink()
        link.mkdir()
        data = self.refused("work", root.pid, f"{link} is not a link to the shared {self.base / 'projects'}",
                            env=self.session_env(profile="personal"))
        self.assertIn("run claude-profile ensure work", data["error"])

    def test_auth_env_vars_give_warnings(self):
        root = self.start_root()
        env = self.session_env(ANTHROPIC_API_KEY="k", CLAUDE_CODE_OAUTH_TOKEN="t")
        data = self.refused("work", root.pid, "already on profile work", env=env)
        expected = ["ANTHROPIC_API_KEY is set; it overrides the profile login, so the account may not change",
                    "CLAUDE_CODE_OAUTH_TOKEN is set; it overrides the profile login, so the account may not change"]
        self.assertEqual(data["warnings"], expected)
        with mock.patch.object(switch, "start_worker", lambda job, env=None: 4242):
            data = self.switch_cli("personal", root.pid, env=env)
        self.assertIs(data["ok"], True)
        self.assertEqual(data["warnings"], expected)
        os.environ.pop("ANTHROPIC_API_KEY")
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN")
        with mock.patch.object(switch, "start_worker", lambda job, env=None: 4242):
            data = self.switch_cli("personal", root.pid, env=self.session_env())
        self.assertNotIn("warnings", data)

    def test_rotation_flag_sets_the_mode(self):
        root = self.start_root()
        seen = []
        with mock.patch.object(switch, "start_worker", lambda job, env=None: seen.append(job) or 4242):
            self.switch_cli("personal", root.pid, "--rotation")
            self.switch_cli("personal", root.pid)
        self.assertEqual([j["mode"] for j in seen], ["rotation", "manual"])

    def test_herdr_pane_and_binary_go_into_the_job_for_both_transports(self):
        root = self.start_root()
        self.use_env(self.session_env(herdr=True, HERDR_PANE_ID="w1:p1"))
        job = switch.precheck("personal", SID, str(root.pid), False, dict(os.environ))
        self.assertEqual((job["transport"], job["root_pane_id"], job["herdr"]),
                         ("supervisor", "w1:p1", str(self.fake / "herdr")))
        self.use_env(self.session_env(supervised=False, herdr=True, HERDR_PANE_ID="w1:p2"))
        job = switch.precheck("personal", SID, str(root.pid), False, dict(os.environ))
        self.assertEqual((job["transport"], job["root_pane_id"], job["pane_id"]), ("herdr-pane", "w1:p2", "w1:p2"))
        self.use_env(self.session_env())
        job = switch.precheck("personal", SID, str(root.pid), False, dict(os.environ))
        self.assertNotIn("root_pane_id", job)

    def test_usage_errors(self):
        root = self.start_root()
        before = self.tree()
        self.use_env(self.session_env())
        for argv in (["--session", SID, "--pid", "abc"], ["--session", "a/b", "--pid", str(root.pid)],
                     ["--session", "", "--pid", "1"], ["--session", SID, "--pid", "1"],
                     ["--session", SID, "--pid", "-5"], ["--pid", str(root.pid)]):
            with self.subTest(argv=argv):
                out, _ = self.run_cli("switch", "personal", *argv, "--json", code=3)
                data = json.loads(out)
                self.assertIs(data["ok"], False)
                self.assertTrue(data["error"])
        self.assertEqual(self.tree(), before)


class SwitchCommandTests(SwitchCase):
    def test_stdout_eof_while_worker_runs(self):
        root = self.start_root("--model", "x", "hello")
        self.plan(check={"data": {"switched": [{"id": "a1", "session_id": "s-a1"}]}},
                  run={"sleep": 3, "data": {"switched": [{"id": "a1", "session_id": "s-a1"}]}})
        env = dict(os.environ)
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.update(self.session_env(herdr=True))
        started = time.monotonic()
        p = subprocess.Popen([sys.executable, str(BIN / "claude-profile"), "switch", "personal", "--session", SID,
                              "--pid", str(root.pid), "--json"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
        try:
            out, err = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            self.fail("switch kept stdout open")
        elapsed = time.monotonic() - started
        worker = switch.lock_holder(SID)
        self.assertIsNotNone(worker)
        self.workers.append(worker)
        self.assertEqual(p.returncode, 0, err)
        self.assertLess(elapsed, 2.0)
        self.assertTrue(alive(worker), "the worker should still be running")
        self.assertEqual(json.loads(out), {"ok": True, "target": "personal", "from": "work",
                                           "transport": "supervisor", "subagents": 1})
        wait_for(lambda: root.poll() is not None, timeout=15, what="root SIGTERM")
        wait_for(lambda: not switch.lock_path(SID).exists() and not alive(worker), what="worker exit")
        self.assertEqual([e["mode"] for e in self.events("herdr-agent")], ["check", "run"])
        [term] = self.events("sigterm")
        self.assertEqual(term["request"]["prompt"], switch.PROMPT_SUBAGENTS.format(target="personal"))
        log = switch.log_path(SID).read_text()
        self.assertIn("lock released", log)
        self.assertNotIn("SIGKILL", log)


    def test_stale_lock_of_dead_pid_does_not_block_switch(self):
        root = self.start_root()
        dead = subprocess.Popen(["true"])
        dead.wait(5)
        path = switch.lock_path(SID)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": dead.pid}))
        self.plan(check={"data": {"switched": []}}, run={"sleep": 2, "data": {"switched": []}})
        data = self.switch_cli("personal", root.pid, env=self.session_env(herdr=True))
        self.assertIs(data["ok"], True)
        worker = switch.lock_holder(SID)
        self.assertIsNotNone(worker)
        self.workers.append(worker)
        self.assertNotEqual(worker, dead.pid)
        self.assertTrue(alive(worker), "the lock should hold the new worker pid")
        wait_for(lambda: root.poll() is not None, timeout=15, what="root SIGTERM")
        wait_for(lambda: not path.exists() and not alive(worker), what="worker exit")
        self.assertIn("lock released", switch.log_path(SID).read_text())


    def test_checked_switch_waits_for_a_busy_herdr_agent(self):
        root = self.start_root()
        busy = {"code": 8, "data": {"error": "another switch-profile is running"}}
        self.plan(check=busy, run=[busy, {"data": {"switched": []}}])
        data = self.switch_cli("personal", root.pid, "--checked", env=self.session_env(herdr=True))
        worker = switch.lock_holder(SID)
        self.assertIsNotNone(worker)
        self.workers.append(worker)
        self.assertEqual((data["ok"], data["subagents"]), (True, 0))
        wait_for(lambda: root.poll() is not None, timeout=20, what="root SIGTERM")
        wait_for(lambda: not switch.lock_path(SID).exists() and not alive(worker), what="worker exit")
        self.assertEqual([e["mode"] for e in self.events("herdr-agent")], ["check", "run", "run"])
        self.assertEqual(len(self.events("sigterm")), 1)
        self.assertEqual(sessions.profile_of(load(), SID), "personal")


class InheritedTrustTests(SwitchCase):
    def setUp(self):
        super().setUp()
        self.parent = Path(os.path.realpath(self.tmp / "mono"))
        self.child = self.parent / "pkg"
        settings = self.child / ".claude" / "settings.local.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"enableAllProjectMcpServers": True, "enabledMcpjsonServers": ["context7"]}))
        self.settings = settings

    def run_switch(self, source, target, claude_json):
        self.trust(claude_json, self.parent)
        claude_json.chmod(0o600)
        before = json.loads(claude_json.read_text())
        raw = claude_json.read_bytes()
        settings = self.settings.read_bytes()
        root = self.start_root(cwd=self.child)
        data = self.switch_cli(target, root.pid, env=self.session_env(profile=source))
        worker = switch.lock_holder(SID)
        if worker:
            self.workers.append(worker)
        self.assertIs(data["ok"], True, data)
        wait_for(lambda: root.poll() is not None, timeout=15, what="root SIGTERM")
        wait_for(lambda: not switch.lock_path(SID).exists(), what="lock release")
        before["projects"][str(self.child)] = {"hasTrustDialogAccepted": True}
        self.assertEqual(json.loads(claude_json.read_text()), before)
        self.assertEqual(claude_json.stat().st_mode & 0o777, 0o600)
        self.assertEqual(Path(f"{claude_json}.claude-profiles.bak").read_bytes(), raw)
        self.assertEqual(self.settings.read_bytes(), settings)
        self.assertIn(f"auto-trusted {self.child} (parent {self.parent} is trusted)",
                      switch.log_path(SID).read_text())

    def test_work_to_personal(self):
        self.run_switch("work", "personal", self.home / ".claude.json")

    def test_personal_to_work(self):
        self.run_switch("personal", "work", self.work / ".claude.json")

    def test_refusals_for_another_reason_write_nothing(self):
        self.trust(self.home / ".claude.json", self.parent)
        root = self.start_root(cwd=self.child)
        self.refused("personal", root.pid, "not logged in",
                     env=self.session_env(FAKE_AUTH=json.dumps({"": {"loggedIn": False}})))
        os.environ.pop("FAKE_AUTH")
        self.plan(check={"code": 3, "data": {"untrusted": ["/x/agent"]}})
        self.refused("personal", root.pid, "sub-agent folders are not trusted", env=self.session_env(herdr=True))
        path = switch.lock_path(SID)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": os.getpid()}))
        self.refused("personal", root.pid, "already running", retryable=True)

    def test_no_trusted_parent_or_only_home(self):
        child = Path(os.path.realpath(self.home)) / "proj"
        child.mkdir()
        (child / ".mcp.json").write_text("{}")
        root = self.start_root(cwd=child)
        message = (f"{child} is not trusted in profile personal; run personal-claude there once and accept "
                   f"the trust dialog")
        self.assertEqual(self.refused("personal", root.pid, message)["error"], message)
        self.trust(self.home / ".claude.json", os.path.realpath(self.home))
        self.assertEqual(self.refused("personal", root.pid, message)["error"], message)

    def test_failed_write_releases_the_lock_and_starts_no_worker(self):
        claude_json = self.work / ".claude.json"
        self.trust(claude_json, self.parent)
        raw = claude_json.read_bytes()
        root = self.start_root(cwd=self.child)
        self.use_env(self.session_env(profile="personal"))
        with mock.patch.object(switch, "atomic_write", side_effect=OSError("read-only")), \
                mock.patch.object(switch.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            out, _ = self.run_cli("switch", "work", "--session", SID, "--pid", str(root.pid), "--json", code=3)
        self.assertEqual(json.loads(out)["error"],
                         f"cannot record trust for {self.child} in {claude_json}; run work-claude there once and "
                         f"accept the trust dialog")
        self.assertFalse([c for c in popen.call_args_list if "switch-worker" in c.args[0]])
        self.assertFalse(switch.lock_path(SID).exists())
        self.assertEqual(claude_json.read_bytes(), raw)
        self.assertEqual(self.events("sigterm"), [])


class WorkerTests(SwitchCase):
    def job(self, root, env, cont=False):
        self.use_env(env)
        return switch.precheck("personal", SID, str(root.pid), cont, dict(os.environ))

    def run_worker(self, job):
        switch.set_lock_owner(SID, os.getpid())
        env = dict(os.environ, **{switch.JOB_ENV: json.dumps(job)})
        return switch.run_worker(SID, env)

    def assert_released(self):
        self.assertFalse(switch.lock_path(SID).exists())
        log = switch.log_path(SID).read_text()
        self.assertIn("lock released", log)
        self.assertNotIn("SIGKILL", log)
        self.assertNotIn("/exit", log)
        return log

    def test_order_request_only_before_sigterm_and_copy(self):
        short = SID[:8]
        for rel, text in ((f"file-history/{SID}/a", "new a"), (f"file-history/{SID}/sub/b", "b"),
                          (f"tasks/session-{short}/1.json", "task"), (f"teams/session-{short}/t.json", "team"),
                          ("file-history/OTHER/x", "other")):
            (self.work / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.work / rel).write_text(text)
        (self.base / f"file-history/{SID}").mkdir(parents=True)
        (self.base / f"file-history/{SID}/a").write_text("old a")
        root = self.start_root("--model", "x", "-c", "hello")
        self.plan(run={"data": {"skipped": [{"id": "z", "reason": "closed"}]}})
        job = self.job(root, self.session_env(herdr=True))
        self.assertEqual(job["subagents"], 0)
        self.assertEqual(self.run_worker(job), 0)
        root.wait(5)
        kinds = [e["event"] for e in self.events() if e["event"] != "root-start"]
        self.assertEqual(kinds, ["herdr-agent", "ha-help", "herdr-agent", "sigterm", "ha-release"])
        check, run = self.events("herdr-agent")
        [term] = self.events("sigterm")
        self.assertEqual(run["argv"], ["switch-profile", "--root", SID, "--config-dir", "", "--target-name",
                                       "personal", "--hold-pid", str(os.getpid()), "--working-timeout", "300",
                                       "--json"])
        [release] = self.events("ha-release")
        self.assertEqual(release["argv"], ["switch-profile", "--root", SID, "--release"])
        self.assertEqual(run["requests"], [])
        req = term["request"]
        self.assertIsNotNone(req, "the request file must exist when SIGTERM arrives")
        req.pop("requested_at")
        self.assertEqual(req, {"version": 1, "session_id": SID, "target": "personal", "config_dir": "",
                               "from": "work", "continue": False, "prompt": "",
                               "subagents": {"switched": [], "failed": []}})
        self.assertEqual(len(self.events("sigterm")), 1)
        self.assertEqual((self.base / f"file-history/{SID}/a").read_text(), "old a")
        self.assertEqual((self.base / f"file-history/{SID}/sub/b").read_text(), "b")
        self.assertEqual((self.base / f"tasks/session-{short}/1.json").read_text(), "task")
        self.assertEqual((self.base / f"teams/session-{short}/t.json").read_text(), "team")
        self.assertFalse((self.base / "file-history/OTHER").exists())
        self.assertEqual(sessions.profile_of(load(), SID), "personal")
        self.assertTrue(supervisor.request_path(root.pid).exists())
        self.assert_released()

    def test_to_other_profile_passes_config_dir(self):
        root = self.start_root()
        env = self.session_env(profile="personal", herdr=True)
        self.use_env(env)
        job = switch.precheck("work", SID, str(root.pid), False, dict(os.environ))
        self.assertEqual(self.run_worker(job), 0)
        root.wait(5)
        run = self.events("herdr-agent")[-1]
        self.assertEqual(run["argv"][3:5], ["--config-dir", str(self.work)])
        req = self.events("sigterm")[0]["request"]
        self.assertEqual((req["target"], req["from"], req["config_dir"]), ("work", "personal", str(self.work)))

    def test_partial_failure_still_switches_root(self):
        root = self.start_root()
        self.plan(run={"code": 1, "data": {"switched": [{"id": "a1", "session_id": "x"}],
                                           "failed": [{"id": "b2", "error": "still running"}]}})
        job = self.job(root, self.session_env(herdr=True))
        self.assertEqual(self.run_worker(job), 0)
        root.wait(5)
        req = self.events("sigterm")[0]["request"]
        self.assertEqual(req["subagents"], {"switched": ["a1"], "failed": ["b2"]})
        self.assertIs(req["continue"], True)
        kinds = [e["event"] for e in self.events()]
        [release] = self.events("ha-release")
        self.assertEqual(release["argv"], ["switch-profile", "--root", SID, "--release"])
        self.assertGreater(kinds.index("ha-release"), kinds.index("sigterm"))
        log = self.assert_released()
        self.assertIn("b2", log)

    def busy_sleep(self, action=None):
        real_sleep, waits = time.sleep, []

        def sleep(seconds):
            if seconds != switch.HERDR_BUSY_POLL:
                return real_sleep(seconds)
            waits.append(seconds)
            if action:
                action()

        return mock.patch.object(switch.time, "sleep", sleep), waits

    def test_worker_retries_until_the_herdr_lock_is_free(self):
        busy = {"code": 8, "data": {"error": "tree is busy"}}
        root = self.start_root()
        self.plan(run=[busy, busy, dict(busy, code=3), {"data": {"switched": [{"id": "a1", "session_id": "x"}]}}])
        job = self.job(root, self.session_env(herdr=True))
        patch, waits = self.busy_sleep()
        with patch:
            self.assertEqual(self.run_worker(job), 0)
        root.wait(5)
        self.assertEqual(waits, [2.0, 2.0, 2.0])
        self.assertEqual([e["mode"] for e in self.events("herdr-agent")], ["check"] + ["run"] * 4)
        [term] = self.events("sigterm")
        self.assertEqual(term["request"]["subagents"]["switched"], ["a1"])
        self.assertEqual(sessions.profile_of(load(), SID), "personal")
        self.assertEqual(len(self.events("ha-release")), 1)
        log = self.assert_released()
        self.assertEqual(log.count("herdr-agent is busy with another switch; waiting up to 300s"), 1)

    def test_worker_gives_up_on_a_busy_herdr_agent_after_the_limit(self):
        os.environ[switch.HERDR_BUSY_ENV] = "0.5"
        started = time.monotonic()
        log = self.assert_refusal(8)
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertGreaterEqual(len(self.events("herdr-agent")), 2)
        self.assertIn("waiting up to 0.5s", log)

    def test_worker_stops_waiting_when_the_root_is_gone(self):
        for transport in ("supervisor", "herdr-pane"):
            with self.subTest(transport=transport):
                self.events_file.unlink(missing_ok=True)
                root = self.start_root()
                self.plan(run={"code": 8, "data": {"error": "tree is busy"}})
                job = self.job(root, self.session_env(supervised=transport == "supervisor", herdr=True,
                                                      HERDR_PANE_ID="p9"))
                self.assertEqual(job["transport"], transport)

                def close_root():
                    root.kill()
                    root.wait(5)

                patch, waits = self.busy_sleep(close_root)
                with patch:
                    self.assertEqual(self.run_worker(job), 2)
                self.assertEqual(waits, [2.0])
                self.assertEqual([e["mode"] for e in self.events("herdr-agent")], ["check", "run"])
                self.assertEqual(self.events("sigterm") + self.events("ha-release"), [])
                self.assertEqual(self.herdr_calls("pane", "run"), [])
                self.assertFalse(supervisor.request_path(root.pid).exists())
                self.assertEqual(sessions.profile_of(load(), SID), "work")
                self.assertIn(f"process {root.pid} is gone while herdr-agent was busy", self.assert_released())

    def test_untrusted_refusal_of_the_worker_run_is_not_retried(self):
        root = self.start_root()
        self.plan(run={"code": 8, "data": {"untrusted": ["/x/agent"], "error": "not trusted"}})
        job = self.job(root, self.session_env(herdr=True))
        patch, waits = self.busy_sleep()
        with patch:
            self.assertEqual(self.run_worker(job), 2)
        self.assertEqual(waits, [])
        self.assertEqual([e["mode"] for e in self.events("herdr-agent")], ["check", "run"])
        self.assertIsNone(root.poll())
        self.assertNotIn("is busy with another switch", self.assert_released())

    def test_herdr_agent_error_leaves_root_untouched(self):
        os.environ[switch.HERDR_BUSY_ENV] = "0"
        for plan in ({"code": 2}, {"code": 3}, {"code": 0, "raw": "not json"}):
            with self.subTest(plan=plan):
                self.events_file.unlink(missing_ok=True)
                root = self.start_root()
                self.plan(run=plan)
                job = self.job(root, self.session_env(herdr=True))
                self.assertEqual(self.run_worker(job), 2)
                time.sleep(0.2)
                self.assertIsNone(root.poll())
                self.assertEqual(self.events("sigterm"), [])
                self.assertFalse(supervisor.request_path(root.pid).exists())
                self.assertEqual(sessions.profile_of(load(), SID), "work")
                self.assertIn("left on work", self.assert_released())
                root.kill()
                root.wait(5)

    def test_no_sigterm_when_parent_is_not_the_supervisor(self):
        root = self.start_root()
        job = self.job(root, self.session_env())
        job["supervisor_pid"] = 1
        self.assertEqual(self.run_worker(job), 3)
        time.sleep(0.2)
        self.assertIsNone(root.poll())
        self.assertEqual(self.events("sigterm"), [])
        self.assertFalse(supervisor.request_path(root.pid).exists())
        self.assertIn("not the supervisor", self.assert_released())

    def test_switched_subagents_set_continue_and_prompt_b(self):
        for cont in (False, True):
            with self.subTest(cont=cont):
                self.events_file.unlink(missing_ok=True)
                root = self.start_root()
                self.plan(run={"data": {"switched": [{"id": "a1", "session_id": "x"}]}})
                job = self.job(root, self.session_env(herdr=True), cont=cont)
                self.assertEqual(self.run_worker(job), 0)
                root.wait(5)
                req = self.events("sigterm")[0]["request"]
                self.assertIs(req["continue"], True)
                self.assertEqual(req["prompt"], "Session relaunched on the personal profile. For each live "
                                                "sub-agent listed in the session context run herdr-agent wait <id> --close "
                                                "in the background; for one whose status is api_error run "
                                                "herdr-agent send <id> --prompt continue --wait --close in the background "
                                                "instead. Then continue.")

    def test_continue_without_subagents_uses_prompt_a(self):
        root = self.start_root()
        job = self.job(root, self.session_env(), cont=True)
        self.assertEqual(job["subagents"], 0)
        self.assertEqual(self.run_worker(job), 0)
        root.wait(5)
        req = self.events("sigterm")[0]["request"]
        self.assertIs(req["continue"], True)
        self.assertEqual(req["prompt"], "Continue from where you stopped. The session was switched to the "
                                        "personal profile.")
        self.assertEqual(self.events("herdr-agent"), [])

    def test_root_that_ignores_sigterm(self):
        os.environ[switch.TERM_WAIT_ENV] = "0.5"
        root = self.start_root(env={"FAKE_ROOT_IGNORE": "5"})
        job = self.job(root, self.session_env())
        self.assertEqual(self.run_worker(job), 3)
        self.assertEqual(len(self.events("sigterm")), 2)
        self.assertIsNone(root.poll())
        self.assertFalse(supervisor.request_path(root.pid).exists())
        self.assertIn("still running after two SIGTERMs", self.assert_released())
        self.assertEqual(sessions.profile_of(load(), SID), "work")

    def test_herdr_pane_sigterm_ignored_rerecords_from(self):
        os.environ[switch.TERM_WAIT_ENV] = "0.5"
        root = self.start_root(env={"FAKE_ROOT_IGNORE": "5"})
        job = self.job(root, self.session_env(supervised=False, herdr=True, HERDR_PANE_ID="p9"))
        self.assertEqual(job["transport"], "herdr-pane")
        self.assertEqual(self.run_worker(job), 3)
        self.assertEqual(sessions.profile_of(load(), SID), "work")
        self.assertEqual(self.herdr_calls("pane", "run"), [])
        [note] = self.herdr_calls("notification", "show")
        self.assertIn("work -> personal failed (exit 3)", note[note.index("--body") + 1])
        log = self.assert_released()
        self.assertIn("re-recorded as work", log)
        self.assertIn("notified:", log)

    def test_herdr_pane_run_failure_rerecords_from(self):
        root = self.start_root()
        job = self.job(root, self.session_env(supervised=False, herdr=True, HERDR_PANE_ID="p9"))
        job["herdr"] = str(self.tmp / "missing-herdr")
        self.assertEqual(self.run_worker(job), 4)
        root.wait(5)
        self.assertEqual(sessions.profile_of(load(), SID), "work")
        self.assertIn("re-recorded as work", self.assert_released())

    def test_herdr_pane_fallback(self):
        root = self.start_root("--model", "x", "-c", "hello world")
        self.plan(run={"data": {"switched": [{"id": "a1", "session_id": "x"}]}})
        env = self.session_env(supervised=False, herdr=True, HERDR_PANE_ID="p9")
        job = self.job(root, env)
        self.assertEqual(job["transport"], "herdr-pane")
        self.assertEqual(self.run_worker(job), 0)
        root.wait(5)
        kinds = [e["event"] for e in self.events() if e["event"] != "root-start"]
        self.assertEqual(kinds, ["herdr-agent", "ha-help", "herdr-agent", "herdr", "sigterm", "herdr", "ha-release"])
        self.assertIsNone(self.events("sigterm")[0]["request"])
        prompt = switch.PROMPT_SUBAGENTS.format(target="personal")
        expected = (f"cd {shlex.quote(str(self.cwd))} && CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1 "
                    f"{shlex.quote(str(self.bin / 'personal-claude'))} --resume {SID} --model x {shlex.quote(prompt)}")
        self.assertEqual(self.herdr_calls("pane", "get"), [["pane", "get", "p9"]])
        self.assertEqual(self.herdr_calls("pane", "run"), [["pane", "run", "p9", expected]])
        self.assertEqual(self.herdr_calls("notification"), [])
        self.assertEqual(list((self.state / "switch").glob("*.json")), [])
        self.assert_released()

    def run_request(self, job):
        self.assertEqual(self.run_worker(job), 0)
        wait_for(lambda: self.events("sigterm"), what="root SIGTERM")
        return self.events("sigterm")[0]["request"]

    def test_rotation_mode_passes_30s_and_manual_300s(self):
        for mode, value in (("rotation", "30"), ("manual", "300")):
            with self.subTest(mode=mode):
                self.events_file.unlink(missing_ok=True)
                root = self.start_root()
                job = self.job(root, self.session_env(herdr=True))
                job["mode"] = mode
                self.run_request(job)
                root.wait(5)
                run = self.events("herdr-agent")[-1]["argv"]
                self.assertEqual(run[run.index("--working-timeout") + 1], value)
                self.assertEqual(run[run.index("--hold-pid") + 1], str(os.getpid()))

    def test_release_after_herdr_agent_failure(self):
        root = self.start_root()
        self.plan(run={"code": 2})
        job = self.job(root, self.session_env(herdr=True))
        self.assertEqual(self.run_worker(job), 2)
        [release] = self.events("ha-release")
        self.assertEqual(release["argv"], ["switch-profile", "--root", SID, "--release"])
        log = self.assert_released()
        self.assertIn("tree marker of", log)
        self.assertLess(log.index("tree marker of"), log.index("lock released"))
        self.assertEqual(len(self.herdr_calls("notification", "show")), 1)
        root.kill()
        root.wait(5)

    def assert_refusal(self, code):
        root = self.start_root()
        self.plan(run={"code": code, "data": {"error": "tree is busy"}})
        job = self.job(root, self.session_env(herdr=True))
        self.assertEqual(self.run_worker(job), 2)
        time.sleep(0.2)
        self.assertIsNone(root.poll())
        self.assertEqual(self.events("sigterm"), [])
        self.assertEqual(self.events("ha-release"), [])
        self.assertFalse(supervisor.request_path(root.pid).exists())
        self.assertEqual(sessions.profile_of(load(), SID), "work")
        log = self.assert_released()
        self.assertIn(f"herdr-agent switch-profile refused (exit {code}): tree is busy; "
                      "the root session is left on work", log)
        self.assertNotIn("tree marker of", log)
        root.kill()
        root.wait(5)
        return log

    def test_refusal_exit_8_of_new_cli_sends_no_release(self):
        os.environ[switch.HERDR_BUSY_ENV] = "0"
        self.assert_refusal(8)

    def test_refusal_exit_3_of_old_cli_sends_no_release(self):
        os.environ["FAKE_HA_OLD"] = "1"
        os.environ[switch.HERDR_BUSY_ENV] = "0"
        self.assert_refusal(3)

    def test_exit_3_of_new_cli_and_exit_8_of_old_cli_are_plain_failures(self):
        os.environ[switch.HERDR_BUSY_ENV] = "0"
        for old, code in ((False, 3), (True, 8)):
            with self.subTest(old=old, code=code):
                self.events_file.unlink(missing_ok=True)
                if old:
                    os.environ["FAKE_HA_OLD"] = "1"
                else:
                    os.environ.pop("FAKE_HA_OLD", None)
                root = self.start_root()
                self.plan(run={"code": code})
                job = self.job(root, self.session_env(herdr=True))
                self.assertEqual(self.run_worker(job), 2)
                log = self.assert_released()
                self.assertIn(f"herdr-agent switch-profile failed (exit {code})", log)
                self.assertNotIn("refused", log)
                self.assertEqual(len(self.events("ha-release")), 0 if old else 1)
                root.kill()
                root.wait(5)

    def test_no_release_without_herdr_agent(self):
        root = self.start_root()
        job = self.job(root, self.session_env())
        self.run_request(job)
        root.wait(5)
        self.assertEqual(self.events("ha-help") + self.events("ha-release"), [])

    def test_old_herdr_agent_is_called_without_new_flags(self):
        os.environ["FAKE_HA_OLD"] = "1"
        root = self.start_root()
        self.plan(run={"code": 1, "data": {"failed": [{"id": "b2", "error": "still running"}]}})
        job = self.job(root, self.session_env(herdr=True))
        req = self.run_request(job)
        root.wait(5)
        run = self.events("herdr-agent")[-1]["argv"]
        self.assertEqual(run, ["switch-profile", "--root", SID, "--config-dir", "", "--target-name", "personal",
                               "--json"])
        self.assertEqual(self.events("ha-release"), [])
        self.assertEqual(req["prompt"], switch.PROMPT_SUBAGENTS.format(target="personal"))
        self.assertIn("does not support --hold-pid", self.assert_released())

    def test_prompt_names_fallback_and_dead_sub_agents(self):
        root = self.start_root()
        self.plan(run={"code": 1, "data": {"switched": [], "live": ["a2"],
                                           "failed": [{"id": "a2", "fallback": "previous profile"},
                                                      {"id": "a3", "dead": True}]}})
        req = self.run_request(self.job(root, self.session_env(herdr=True)))
        root.wait(5)
        self.assertEqual(req["prompt"], switch.choose_prompt("personal", ["a2"], ["a2"], ["a3"], False))
        self.assertTrue(req["prompt"].startswith(switch.PROMPT_SUBAGENTS.format(target="personal")))
        self.assertIn("still run on the previous profile: a2.", req["prompt"])
        self.assertIn("claude --resume <session id>: a3.", req["prompt"])

    def test_only_dead_sub_agents_do_not_ask_to_wait(self):
        root = self.start_root()
        self.plan(run={"code": 1, "data": {"live": [], "failed": [{"id": "a3", "dead": True}]}})
        req = self.run_request(self.job(root, self.session_env(herdr=True)))
        root.wait(5)
        self.assertNotIn("herdr-agent wait", req["prompt"])
        self.assertIn(": a3.", req["prompt"])

    def test_waits_for_the_root_turn_before_the_request(self):
        root = self.start_root()
        self.herdr_set(panes={"w1:p1": ["working", "working", "idle"]})
        job = self.job(root, self.session_env(herdr=True, HERDR_PANE_ID="w1:p1"))
        req = self.run_request(job)
        root.wait(5)
        self.assertIsNotNone(req)
        self.assertEqual(len(self.herdr_calls("pane", "get")), 3)
        kinds = [e["event"] if e["event"] != "herdr" else e["argv"][1] for e in self.events()]
        self.assertLess(len(kinds) - 1 - kinds[::-1].index("get"), kinds.index("sigterm"))
        log = self.assert_released()
        self.assertIn("root pane w1:p1 is working; waiting up to 300s", log)
        self.assertIn("root pane w1:p1 is idle; the root turn ended", log)

    def test_rotation_waits_at_most_30s_for_the_root_turn(self):
        root = self.start_root()
        self.herdr_set(panes={"w1:p1": ["working", "idle"]})
        job = self.job(root, self.session_env(herdr=True, HERDR_PANE_ID="w1:p1"))
        job["mode"] = "rotation"
        self.run_request(job)
        root.wait(5)
        self.assertIn("waiting up to 30s", self.assert_released())

    def test_other_root_states_are_not_waited_for(self):
        for status in ("blocked", "unknown", "idle"):
            with self.subTest(status=status):
                self.events_file.unlink(missing_ok=True)
                switch.log_path(SID).unlink(missing_ok=True)
                root = self.start_root()
                self.herdr_set(panes={"w1:p1": [status, "working"]})
                self.run_request(self.job(root, self.session_env(herdr=True, HERDR_PANE_ID="w1:p1")))
                root.wait(5)
                self.assertEqual(len(self.herdr_calls("pane", "get")), 1)
                self.assertNotIn("waiting up to", self.assert_released())

    def test_root_still_working_after_the_limit_is_switched_anyway(self):
        os.environ[switch.WORKING_MANUAL_ENV] = "0.6"
        root = self.start_root()
        self.herdr_set(panes={"w1:p1": ["working"]})
        started = time.monotonic()
        self.run_request(self.job(root, self.session_env(herdr=True, HERDR_PANE_ID="w1:p1")))
        root.wait(5)
        self.assertGreaterEqual(time.monotonic() - started, 0.6)
        self.assertIn("root pane w1:p1 is still working after 0.6s; switching anyway", self.assert_released())

    def test_unknown_root_pane_is_not_waited_for(self):
        for extra, line in (({}, "the root pane is unknown"),
                            ({"HERDR_PANE_ID": "w1:gone"}, "cannot read the status of root pane w1:gone")):
            with self.subTest(extra=extra):
                switch.log_path(SID).unlink(missing_ok=True)
                root = self.start_root()
                self.run_request(self.job(root, self.session_env(herdr=True, **extra)))
                root.wait(5)
                self.assertIn(line, self.assert_released())

    def test_herdr_pane_waits_for_the_root_turn_before_sigterm(self):
        root = self.start_root("--model", "x")
        self.herdr_set(panes={"p9": ["working", "idle"]})
        job = self.job(root, self.session_env(supervised=False, herdr=True, HERDR_PANE_ID="p9"))
        self.assertEqual(self.run_worker(job), 0)
        root.wait(5)
        kinds = [e["event"] if e["event"] != "herdr" else e["argv"][1] for e in self.events()]
        self.assertEqual(kinds[kinds.index("ha-help"):], ["ha-help", "herdr-agent", "get", "get", "sigterm", "run",
                                                          "ha-release"])

    def test_herdr_pane_falls_back_to_the_previous_profile(self):
        rotation.save_binding(rotation.new_binding(SID, ["work", "personal"]))
        rotation.note_switch(SID, "personal")
        root = self.start_root("--model", "x")
        self.herdr_set(run_fail=1)
        job = self.job(root, self.session_env(supervised=False, herdr=True, HERDR_PANE_ID="p9"))
        self.assertEqual(self.run_worker(job), 5)
        root.wait(5)
        first, second = self.herdr_calls("pane", "run")
        self.assertIn(shlex.quote(str(self.bin / "personal-claude")), first[3])
        self.assertEqual(second[3], f"cd {shlex.quote(str(self.cwd))} && CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1 "
                                    f"{shlex.quote(str(self.bin / 'work-claude'))} --resume {SID} --model x")
        self.assertEqual(sessions.profile_of(load(), SID), "work")
        self.assertEqual(rotation.load_binding(SID)["last_target"], "work")
        self.assertEqual(len(self.herdr_calls("notification", "show")), 1)
        log = self.assert_released()
        self.assertIn("relaunching the root session on work", log)
        self.assertIn("relaunched on work, not on personal", log)

    def test_herdr_pane_fallback_failure_is_logged_and_notified(self):
        root = self.start_root("--model", "x")
        self.herdr_set(run_fail=2)
        job = self.job(root, self.session_env(supervised=False, herdr=True, HERDR_PANE_ID="p9"))
        self.assertEqual(self.run_worker(job), 4)
        root.wait(5)
        self.assertEqual(len(self.herdr_calls("pane", "run")), 2)
        self.assertEqual(sessions.profile_of(load(), SID), "work")
        [note] = self.herdr_calls("notification", "show")
        self.assertIn("failed (exit 4)", note[note.index("--body") + 1])
        log = self.assert_released()
        self.assertIn("relaunched on neither personal nor work", log)
        self.assertIn("re-recorded as work", log)

    def test_no_notification_outside_herdr(self):
        root = self.start_root()
        job = self.job(root, self.session_env())
        job["supervisor_pid"] = 1
        job["herdr"] = str(self.fake / "herdr")
        self.assertEqual(self.run_worker(job), 3)
        self.assertEqual(self.herdr_calls("notification"), [])
        root.kill()
        root.wait(5)

    def test_pane_status(self):
        herdr = str(self.fake / "herdr")
        self.herdr_set(panes={"w1:p1": ["blocked"]})
        self.assertEqual(switch.pane_status(herdr, "w1:p1"), "blocked")
        self.assertIsNone(switch.pane_status(herdr, "w1:none"))
        self.assertIsNone(switch.pane_status(str(self.tmp / "missing"), "w1:p1"))
        self.assertIsNone(switch.pane_status(herdr, ""))

    def test_worker_without_lock_does_nothing(self):
        root = self.start_root()
        job = self.job(root, self.session_env())
        os.environ[switch.LOCK_WAIT_ENV] = "0.2"
        env = dict(os.environ, **{switch.JOB_ENV: json.dumps(job)})
        self.assertEqual(switch.run_worker(SID, env), 1)
        self.assertEqual(self.events("sigterm"), [])
        self.assertIsNone(root.poll())

    def test_worker_rejects_missing_job(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(switch.run_worker(SID, {}), 2)
            self.assertEqual(switch.run_worker(SID, {switch.JOB_ENV: json.dumps({"session_id": "other"})}), 2)
        self.assertIn(switch.JOB_ENV, err.getvalue())


class TrustTests(ProfileCase):
    def setUp(self):
        super().setUp()
        self.root = Path(os.path.realpath(self.tmp)) / "w"
        self.child = self.root / "repo" / "pkg"
        self.child.mkdir(parents=True)
        self.json = self.tmp / "claude.json"

    def write(self, projects):
        self.json.write_text(json.dumps({"projects": projects}))

    def test_trusted_ancestor_and_false_does_not_stop_the_walk(self):
        self.write({str(self.root): {"hasTrustDialogAccepted": True},
                    str(self.root / "repo"): {"hasTrustDialogAccepted": False}})
        self.assertTrue(switch.is_trusted(self.child, self.json))
        self.write({str(self.root / "repo"): {"hasTrustDialogAccepted": False}})
        self.assertFalse(switch.is_trusted(self.child, self.json))
        self.assertFalse(switch.is_trusted(self.child, self.tmp / "missing.json"))

    def test_mcp_preapproval_needs_exact_entry(self):
        self.write({str(self.root): {"hasTrustDialogAccepted": True}})
        settings = self.child / ".claude" / "settings.local.json"
        settings.parent.mkdir()
        for body, trusted in (({"enableAllProjectMcpServers": False}, True), ({"enabledMcpjsonServers": []}, True),
                              ({"enableAllProjectMcpServers": True}, False),
                              ({"enabledMcpjsonServers": ["c7"]}, False)):
            with self.subTest(body=body):
                settings.write_text(json.dumps(body))
                self.assertEqual(switch.is_trusted(self.child, self.json), trusted)
        settings.unlink()
        (self.child / ".mcp.json").write_text("{}")
        self.assertFalse(switch.is_trusted(self.child, self.json))
        self.write({str(self.child): {"hasTrustDialogAccepted": True}})
        self.assertTrue(switch.is_trusted(self.child, self.json))

    def test_trusted_parent_is_the_nearest_strict_ancestor(self):
        (self.child / ".mcp.json").write_text("{}")
        yes = {"hasTrustDialogAccepted": True}
        self.write({str(self.root): yes, str(self.root / "repo"): yes, str(self.child): yes})
        self.assertEqual(switch.trusted_parent(self.child, self.json), self.root / "repo")
        self.write({str(self.root): yes, str(self.root / "repo"): {"hasTrustDialogAccepted": False}})
        self.assertEqual(switch.trusted_parent(self.child, self.json), self.root)
        self.write({str(self.child): yes})
        self.assertIsNone(switch.trusted_parent(self.child, self.json))
        self.write({os.path.realpath(self.home): yes})
        self.assertIsNone(switch.trusted_parent(Path(os.path.realpath(self.home)) / "x", self.json))
        for body in ("{", json.dumps({"projects": []})):
            self.json.write_text(body)
            self.assertIsNone(switch.trusted_parent(self.child, self.json))
        self.assertIsNone(switch.trusted_parent(self.child, self.tmp / "missing.json"))

    def test_grant_trust_in_a_folder_with_mcp_json(self):
        (self.child / ".mcp.json").write_text("{}")
        self.json.write_text(json.dumps({"other": 1, "projects": {str(self.child): {"allowedTools": ["x"]}}}))
        link = self.tmp / "link.json"
        link.symlink_to(self.json)
        self.assertTrue(switch.grant_trust(link, self.child))
        self.assertTrue(link.is_symlink())
        self.assertEqual(json.loads(self.json.read_text()),
                         {"other": 1, "projects": {str(self.child): {"allowedTools": ["x"],
                                                                     "hasTrustDialogAccepted": True}}})
        before = self.json.stat().st_mtime_ns
        self.assertTrue(switch.grant_trust(self.json, self.child))
        self.assertEqual(self.json.stat().st_mtime_ns, before)

    def test_grant_trust_keeps_a_concurrent_change(self):
        real_write = switch.atomic_write
        for changes, granted in ((1, True), (2, False)):
            with self.subTest(changes=changes):
                self.write({})
                calls = []

                def racing(*args):
                    calls.append(1)
                    if len(calls) <= changes:
                        data = json.loads(self.json.read_text())
                        data[f"theirs{len(calls)}"] = "x" * len(calls)
                        self.json.write_text(json.dumps(data))
                    return real_write(*args)

                with mock.patch.object(switch, "atomic_write", racing):
                    self.assertIs(switch.grant_trust(self.json, self.child), granted)
                data = json.loads(self.json.read_text())
                self.assertEqual(data["theirs1"], "x")
                self.assertEqual(str(self.child) in data["projects"], granted)
                self.assertEqual(list(self.tmp.glob(".claude.json.*")), [])

    def test_grant_trust_does_not_create_or_repair_a_file(self):
        missing = self.tmp / "missing.json"
        self.assertFalse(switch.grant_trust(missing, self.child))
        self.assertFalse(missing.exists())
        for body in ("{", "[]", json.dumps({"projects": []})):
            self.json.write_text(body)
            self.assertFalse(switch.grant_trust(self.json, self.child))
            self.assertEqual(self.json.read_text(), body)

    def test_trust_file_per_profile(self):
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        cfg = load()
        self.assertEqual(switch.trust_file(cfg, "personal"), self.home / ".claude.json")
        self.assertEqual(switch.trust_file(cfg, "work"), self.home / ".claude-work" / ".claude.json")


class HerdrAgentTests(ProfileCase):
    def setUp(self):
        super().setUp()
        for var in HERDR_VARS:
            os.environ.pop(var, None)
        self.run_cli("init", "--default", "personal")

    def make(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
        return str(path)

    def test_locator_order(self):
        cache = self.base.joinpath(*switch.HERDR_AGENT_CACHE)
        for ver in ("0.2.1", "0.10.0", "0.6.1"):
            self.make(cache / ver / "skills" / "herdr-agent" / "bin" / "herdr-agent")
        on_path = self.make(self.bin / "herdr-agent")
        configured = self.make(self.tmp / "conf" / "herdr-agent")
        explicit = self.make(self.tmp / "env" / "herdr-agent")
        newest = str(cache / "0.10.0" / "skills" / "herdr-agent" / "bin" / "herdr-agent")
        data = self.config()
        data["switch"] = {"herdr_agent": configured}
        self.config_file.write_text(json.dumps(data))
        env = {"PATH": os.environ["PATH"]}
        self.assertEqual(switch.locate_herdr_agent({**env, "HERDR_AGENT": explicit}), explicit)
        self.assertEqual(switch.locate_herdr_agent({**env, "HERDR_AGENT": str(self.tmp / "nope")}), configured)
        del data["switch"]
        self.config_file.write_text(json.dumps(data))
        self.assertEqual(switch.locate_herdr_agent(env), newest)
        shutil.rmtree(cache)
        self.assertEqual(switch.locate_herdr_agent(env), on_path)
        os.unlink(on_path)
        self.assertIsNone(switch.locate_herdr_agent(env))

    def test_not_in_herdr_means_no_subagents(self):
        explicit = self.make(self.tmp / "env" / "herdr-agent")
        self.assertIsNone(switch.herdr_agent_for({"HERDR_AGENT": explicit}))
        self.assertEqual(switch.herdr_agent_for({"HERDR_AGENT": explicit, "HERDR_ENV": "1"}), explicit)
        self.assertEqual(switch.run_herdr_switch(SID, "", "personal", True, env={"HERDR_AGENT": explicit}),
                         (0, switch.empty_result()))

    def test_run_herdr_switch_parses_and_normalizes(self):
        agent = self.tmp / "ha"
        agent.write_text("#!/bin/sh\nprintf '%s' \"$*\" > \"$(dirname \"$0\")/argv\"\n"
                         "echo '{\"switched\": [{\"id\": \"a\", \"session_id\": \"s\"}], \"failed\": \"bad\"}'\n"
                         "exit 1\n")
        agent.chmod(0o755)
        code, data = switch.run_herdr_switch(SID, "", None, False, env={}, agent=str(agent))
        self.assertEqual(code, 1)
        self.assertEqual(data, {"switched": [{"id": "a", "session_id": "s"}], "skipped": [], "failed": [],
                                "untrusted": [], "live": ["a"]})
        self.assertEqual((self.tmp / "argv").read_text(), f"switch-profile --root {SID} --config-dir  --json")
        code, data = switch.run_herdr_switch(SID, "", None, True, env={}, agent=str(self.tmp / "missing"))
        self.assertEqual(code, 127)
        self.assertIn("error", data)

    def test_soft_timeout_sends_sigterm_before_sigkill(self):
        marker = self.tmp / "got-term"
        agent = self.tmp / "slow-ha"
        agent.write_text(f"#!{sys.executable}\nimport signal, sys, time\n"
                         f"def term(*a):\n    open({str(marker)!r}, 'w').write('term')\n    sys.exit(0)\n"
                         f"signal.signal(signal.SIGTERM, term if sys.argv[-2] != 'ignore' else signal.SIG_IGN)\n"
                         f"time.sleep(30)\n")
        agent.chmod(0o755)
        env = {switch.HERDR_GRACE_ENV: "5"}
        started = time.monotonic()
        code, data = switch.run_herdr_switch(SID, "", None, False, env=env, agent=str(agent), timeout=0.5)
        self.assertEqual(code, 124)
        self.assertIn("timed out after 0.5s (stopped with SIGTERM)", data["error"])
        self.assertEqual(marker.read_text(), "term")
        self.assertLess(time.monotonic() - started, 5)
        env = {switch.HERDR_GRACE_ENV: "0.5"}
        code, data = switch.run_herdr_switch(SID, "", "ignore", False, env=env, agent=str(agent), timeout=0.5)
        self.assertEqual(code, 124)
        self.assertIn("stopped with SIGKILL", data["error"])

    def test_herdr_step_defaults(self):
        self.assertEqual(switch.wait_setting(switch.HERDR_TIMEOUT_ENV, {}), 7200.0)
        self.assertEqual(switch.wait_setting(switch.HERDR_GRACE_ENV, {}), 60.0)
        self.assertEqual(switch.wait_setting(switch.WORKING_ROTATION_ENV, {}), 30.0)
        self.assertEqual(switch.wait_setting(switch.WORKING_MANUAL_ENV, {}), 300.0)
        self.assertEqual(switch.wait_setting(switch.HERDR_BUSY_ENV, {}), 300.0)

    def test_hold_flags_and_probe(self):
        agent = self.tmp / "ha"
        agent.write_text("#!/bin/sh\nprintf '%s' \"$*\" > \"$(dirname \"$0\")/argv\"\n"
                         "case \"$*\" in *--help*) echo 'usage: [--hold-pid PID]';; *) echo '{}';; esac\n")
        agent.chmod(0o755)
        self.assertTrue(switch.supports_hold(str(agent), {}))
        code, data = switch.run_herdr_switch(SID, "", "p", False, env={}, agent=str(agent), hold_pid=77,
                                             working_timeout=30.0)
        self.assertEqual(code, 0)
        self.assertEqual(data["live"], [])
        self.assertEqual((self.tmp / "argv").read_text(), f"switch-profile --root {SID} --config-dir  --target-name p "
                                                          f"--hold-pid 77 --working-timeout 30 --json")
        self.assertEqual(switch.release_tree(str(agent), SID, {})[0], 0)
        self.assertEqual((self.tmp / "argv").read_text(), f"switch-profile --root {SID} --release")
        old = self.tmp / "old-ha"
        old.write_text("#!/bin/sh\necho 'usage: [--config-dir DIR]'\n")
        old.chmod(0o755)
        self.assertFalse(switch.supports_hold(str(old), {}))
        self.assertFalse(switch.supports_hold(str(self.tmp / "missing"), {}))


class HelperTests(unittest.TestCase):
    def test_claude_args(self):
        self.assertEqual(switch.claude_args(["claude", "--model", "x"]), ["--model", "x"])
        self.assertEqual(switch.claude_args(["/usr/bin/node", "/x/cli.js", "-c"]), ["-c"])
        self.assertEqual(switch.claude_args(["/usr/bin/python3", "/f/claude", "a"]), ["a"])

    def test_choose_prompt(self):
        sub, cont = switch.PROMPT_SUBAGENTS.format(target="p"), switch.PROMPT_CONTINUE.format(target="p")
        fb = "These sub-agents could not be switched and still run on the previous profile: a2, a4."
        dead = ("These sub-agents could not be relaunched; resume them by hand with claude --resume <session id>: "
                "a3.")
        self.assertEqual(switch.choose_prompt("p", [], [], [], False), "")
        self.assertEqual(switch.choose_prompt("p", [], [], [], True), cont)
        self.assertEqual(switch.choose_prompt("p", ["a"], [], [], True), sub)
        self.assertEqual(switch.choose_prompt("p", ["a"], [], [], False), sub)
        self.assertEqual(switch.choose_prompt("p", ["a2"], ["a2", "a4"], [], False), f"{sub} {fb}")
        self.assertEqual(switch.choose_prompt("p", ["a1", "a2", "a4"], ["a2", "a4"], ["a3"], False),
                         f"{sub} {fb} {dead}")
        self.assertEqual(switch.choose_prompt("p", [], [], ["a3"], False), dead)
        self.assertEqual(switch.choose_prompt("p", [], [], ["a3"], True), f"{cont} {dead}")

    def test_failed_ids(self):
        failed = [{"id": "a2", "fallback": "previous profile"}, {"id": "a3", "dead": True},
                  {"id": "a5", "error": "x"}, "a6", {"fallback": "previous profile"}]
        self.assertEqual(switch.failed_ids(failed), (["a2"], ["a3"]))

    def test_wait_setting(self):
        self.assertEqual(switch.wait_setting(switch.TERM_WAIT_ENV, {}), 15.0)
        self.assertEqual(switch.wait_setting(switch.TERM_WAIT_ENV, {switch.TERM_WAIT_ENV: "0.5"}), 0.5)
        self.assertEqual(switch.wait_setting(switch.TERM_WAIT_ENV, {switch.TERM_WAIT_ENV: "x"}), 15.0)


if __name__ == "__main__":
    unittest.main()
