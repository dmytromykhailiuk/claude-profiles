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
from contextlib import redirect_stderr
from pathlib import Path

from _base import BIN, ProfileCase

from claude_profiles import sessions, supervisor, switch
from claude_profiles.config import load

SID = "f1a3b623-f4b4-4437-bc2f-597e8cdebc69"
HERDR_VARS = ("HERDR_ENV", "HERDR_AGENT", "HERDR_PANE_ID", "HERDR_AGENT_ID", "HERDR_SOCKET",
              supervisor.SUPERVISOR_PID_ENV, supervisor.DISABLE_DIALOG_ENV, switch.JOB_ENV)

FAKE_ROOT = r'''#!@PYTHON@
import json, os, signal, sys, time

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
mode = "check" if "--check" in argv else "run"
with open(os.environ["FAKE_HA_PLAN"]) as f:
    step = json.load(f).get(mode, {})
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

with open(os.environ["FAKE_EVENTS"], "a") as f:
    f.write(json.dumps({"event": "herdr", "argv": sys.argv[1:]}) + "\n")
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
        os.environ.update({"FAKE_EVENTS": str(self.events_file), "FAKE_HA_PLAN": str(self.ha_plan),
                           "FAKE_STATE": str(self.state), switch.TERM_WAIT_ENV: "5", switch.LOCK_WAIT_ENV: "5"})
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
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.environ.update(env)

    def switch_cli(self, target, pid, *extra, code=0, env=None):
        self.use_env(env if env is not None else self.session_env())
        out, err = self.run_cli("switch", target, "--session", SID, "--pid", str(pid), *extra, "--json",
                                code=code)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 1, out)
        data = json.loads(lines[0])
        self.assertEqual(set(data) - {"error"}, {"ok", "target", "from", "transport", "subagents"})
        return data

    def tree(self):
        out = {}
        for root, dirs, files in os.walk(self.home):
            for name in dirs + files:
                p = Path(root) / name
                st = os.lstat(p)
                out[str(p)] = (st.st_mode, st.st_size, st.st_mtime_ns,
                               os.readlink(p) if os.path.islink(p) else None)
        return out


class PrecheckTests(SwitchCase):
    def refused(self, target, pid, fragment, env=None, code=3):
        before = self.tree()
        data = self.switch_cli(target, pid, code=code, env=env)
        self.assertIs(data["ok"], False)
        self.assertIn(fragment, data["error"])
        self.assertEqual(data["target"], target)
        self.assertEqual(self.tree(), before, "a refused switch changed files")
        self.assertEqual(self.events("sigterm"), [])
        return data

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
        self.refused("personal", root.pid, "already running")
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

    def test_herdr_agent_check_failure(self):
        root = self.start_root()
        self.plan(check={"code": 2, "raw": "usage: herdr-agent ..."})
        self.refused("personal", root.pid, "herdr-agent switch-profile --check failed (exit 2)",
                     env=self.session_env(herdr=True))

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
        self.assertEqual(kinds, ["herdr-agent", "herdr-agent", "sigterm"])
        check, run, term = self.events()[1:]
        self.assertEqual(run["argv"], ["switch-profile", "--root", SID, "--config-dir", "", "--target-name",
                                       "personal", "--json"])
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
        log = self.assert_released()
        self.assertIn("b2", log)

    def test_herdr_agent_error_leaves_root_untouched(self):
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
                                                "sub-agent listed in the session context run herdr-agent wait <id> "
                                                "in the background; for one whose status is api_error run "
                                                "herdr-agent send <id> --prompt continue --wait in the background "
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
        self.assertEqual(self.events("herdr"), [])
        self.assertIn("re-recorded as work", self.assert_released())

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
        self.assertEqual(kinds, ["herdr-agent", "herdr-agent", "sigterm", "herdr"])
        self.assertIsNone(self.events("sigterm")[0]["request"])
        prompt = switch.PROMPT_SUBAGENTS.format(target="personal")
        expected = (f"cd {shlex.quote(str(self.cwd))} && CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1 "
                    f"{shlex.quote(str(self.bin / 'personal-claude'))} --resume {SID} --model x {shlex.quote(prompt)}")
        self.assertEqual(self.events("herdr")[0]["argv"], ["pane", "run", "p9", expected])
        self.assertEqual(list((self.state / "switch").glob("*.json")), [])
        self.assert_released()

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
                                "untrusted": []})
        self.assertEqual((self.tmp / "argv").read_text(), f"switch-profile --root {SID} --config-dir  --json")
        code, data = switch.run_herdr_switch(SID, "", None, True, env={}, agent=str(self.tmp / "missing"))
        self.assertEqual(code, 127)
        self.assertIn("error", data)


class HelperTests(unittest.TestCase):
    def test_claude_args(self):
        self.assertEqual(switch.claude_args(["claude", "--model", "x"]), ["--model", "x"])
        self.assertEqual(switch.claude_args(["/usr/bin/node", "/x/cli.js", "-c"]), ["-c"])
        self.assertEqual(switch.claude_args(["/usr/bin/python3", "/f/claude", "a"]), ["a"])

    def test_choose_prompt(self):
        self.assertEqual(switch.choose_prompt("p", [], False), "")
        self.assertEqual(switch.choose_prompt("p", [], True), switch.PROMPT_CONTINUE.format(target="p"))
        self.assertEqual(switch.choose_prompt("p", ["a"], True), switch.PROMPT_SUBAGENTS.format(target="p"))

    def test_wait_setting(self):
        self.assertEqual(switch.wait_setting(switch.TERM_WAIT_ENV, {}), 15.0)
        self.assertEqual(switch.wait_setting(switch.TERM_WAIT_ENV, {switch.TERM_WAIT_ENV: "0.5"}), 0.5)
        self.assertEqual(switch.wait_setting(switch.TERM_WAIT_ENV, {switch.TERM_WAIT_ENV: "x"}), 15.0)


if __name__ == "__main__":
    unittest.main()
