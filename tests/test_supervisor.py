import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from _base import BIN, ProfileCase

from claude_profiles import supervisor, switch

TIMEOUT = 20

FAKE = r'''#!@PYTHON@
import json, os, signal, sys, time

KEYS = ("CLAUDE_CONFIG_DIR", "CLAUDE_PROFILES_SUPERVISOR_PID", "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG")


def append(path, rec):
    with open(path, "a") as f:
        f.write(json.dumps(rec) + "\n")


with open(os.environ["FAKE_PLAN"]) as f:
    plan = json.load(f)
log = os.environ["FAKE_LOG"]
try:
    with open(log) as f:
        n = sum(1 for _ in f)
except FileNotFoundError:
    n = 0
step = plan[min(n, len(plan) - 1)]
pid = os.getpid()
if "request" in step:
    time.sleep(0.3)
    owner = os.getppid() if step.get("foreign") else pid
    d = os.path.join(os.environ["FAKE_STATE"], "switch")
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, ".tmp-%d" % pid)
    with open(tmp, "w") as f:
        json.dump(step["request"], f)
    os.replace(tmp, os.path.join(d, "%d.json" % owner))
append(log, {
    "argv": sys.argv[1:], "pid": pid, "ppid": os.getppid(), "cwd": os.getcwd(),
    "env": {k: os.environ.get(k) for k in KEYS},
    "signals": {s: repr(signal.getsignal(getattr(signal, s))) for s in ("SIGINT", "SIGTERM", "SIGHUP")},
})
if step.get("stop"):
    os.kill(pid, signal.SIGSTOP)
    append(os.environ["FAKE_EVENTS"], {"resumed": pid})
if "sleep" in step:
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    time.sleep(step["sleep"])
if "kill" in step:
    os.kill(pid, step["kill"])
    time.sleep(5)
sys.exit(step.get("exit", 0))
'''


def _default_signals():
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.SIG_DFL)


def _ignore_sigint():
    _default_signals()
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def stat(pid):
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return r.stdout.strip()


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_for(cond, timeout=10.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def request(sid="S1", target="personal", prompt="", switched=(), failed=(), frm="work"):
    return {"version": 1, "session_id": sid, "target": target, "config_dir": "", "from": frm,
            "continue": bool(prompt), "prompt": prompt, "requested_at": "2026-12-18T10:00:00+00:00",
            "subagents": {"switched": list(switched), "failed": list(failed)}}


class FilterArgsTests(unittest.TestCase):
    def test_drops_every_session_flag_and_trailing_prompt(self):
        argv = ["--resume", "old", "-r", "x", "--continue", "-c", "--session-id", "sid", "--fork-session",
                "-p", "--print", "--from-pr", "12", "--model", "opus", "fix the bug"]
        self.assertEqual(supervisor.filter_args(argv), ["--model", "opus"])

    def test_drops_optional_values_only_when_present(self):
        argv = ["--resume", "--model", "x", "--from-pr", "-c", "-r", "--verbose", "--from-pr"]
        self.assertEqual(supervisor.filter_args(argv), ["--model", "x", "--verbose"])

    def test_drops_equals_forms(self):
        argv = ["--resume=abc", "--session-id=s", "--from-pr=3", "--continue=1", "--print=x", "--model=opus"]
        self.assertEqual(supervisor.filter_args(argv), ["--model=opus"])

    def test_keeps_other_flags_and_their_values(self):
        argv = ["--dangerously-skip-permissions", "--add-dir", "a", "b", "--model", "m", "--verbose",
                "--settings", "s.json", "--some-new-flag", "v", "-x", "-n", "name", "prompt"]
        self.assertEqual(supervisor.filter_args(argv), argv[:-1])

    def test_ide_is_boolean_and_does_not_swallow_the_prompt(self):
        self.assertEqual(supervisor.filter_args(["--ide", "fix the bug"]), ["--ide"])
        self.assertEqual(supervisor.relaunch_args(["--ide", "fix the bug"], "S"), ["--resume", "S", "--ide"])

    def test_variadic_flag_takes_following_positionals(self):
        self.assertEqual(supervisor.filter_args(["--add-dir", "a", "b", "prompt"]), ["--add-dir", "a", "b", "prompt"])

    def test_double_dash_ends_the_flags(self):
        self.assertEqual(supervisor.filter_args(["--model", "m", "--", "-looks like a flag"]), ["--model", "m"])

    def test_empty(self):
        self.assertEqual(supervisor.filter_args([]), [])
        self.assertEqual(supervisor.relaunch_args([], "S"), ["--resume", "S"])

    def test_relaunch_args_resume_once_and_prompt_last(self):
        argv = ["--resume", "old", "--model", "m", "-c", "old prompt"]
        before = list(argv)
        out = supervisor.relaunch_args(argv, "S9", "Continue now")
        self.assertEqual(out, ["--resume", "S9", "--model", "m", "Continue now"])
        self.assertEqual(argv, before)
        self.assertEqual(supervisor.relaunch_args(argv, "S9"), ["--resume", "S9", "--model", "m"])
        self.assertEqual(supervisor.relaunch_args(["--resume=old"], "S9", ""), ["--resume", "S9"])


class ChildEnvTests(unittest.TestCase):
    def test_default_profile_unsets_config_dir(self):
        env = {"CLAUDE_CONFIG_DIR": "/x", "KEEP": "1"}
        out = supervisor.child_env(env, None, 42, False)
        self.assertEqual(out, {"KEEP": "1", supervisor.SUPERVISOR_PID_ENV: "42"})
        self.assertEqual(env, {"CLAUDE_CONFIG_DIR": "/x", "KEEP": "1"})

    def test_switched_sets_dialog_and_config_dir(self):
        out = supervisor.child_env({}, Path("/p/.claude-work"), 7, True)
        self.assertEqual(out, {"CLAUDE_CONFIG_DIR": "/p/.claude-work", supervisor.SUPERVISOR_PID_ENV: "7",
                               supervisor.DISABLE_DIALOG_ENV: "1"})
        self.assertEqual(supervisor.SUPERVISOR_PID_ENV, "CLAUDE_PROFILES_SUPERVISOR_PID")
        self.assertEqual(supervisor.DISABLE_DIALOG_ENV, "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG")


class RequestHelperTests(ProfileCase):
    def test_paths(self):
        self.assertEqual(supervisor.switch_dir(), self.state / "switch")
        self.assertEqual(supervisor.done_dir(), self.state / "switch" / "done")
        self.assertEqual(supervisor.request_path(123), self.state / "switch" / "123.json")
        self.assertEqual(supervisor.done_path("a/b c", 5), self.state / "switch" / "done" / "a_b_c-5.json")

    def test_read_request(self):
        path = self.state / "switch" / "1.json"
        self.assertIsNone(supervisor.read_request(path))
        path.parent.mkdir(parents=True)
        path.write_text("not json")
        self.assertEqual(supervisor.read_request(path), {})
        path.write_text("[1]")
        self.assertEqual(supervisor.read_request(path), {})
        path.write_text(json.dumps(request()))
        self.assertEqual(supervisor.read_request(path), request())

    def test_archive_request(self):
        path = supervisor.request_path(5)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(request("S5")))
        dest = supervisor.archive_request(path, request("S5"))
        self.assertFalse(path.exists())
        self.assertEqual(dest.parent, supervisor.done_dir())
        self.assertTrue(dest.name.startswith("S5-"))
        self.assertEqual(json.loads(dest.read_text()), request("S5"))
        path.write_text("garbage")
        dest = supervisor.archive_request(path, {}, aborted=True)
        self.assertFalse(path.exists())
        self.assertTrue(dest.name.startswith("pid5-"))
        self.assertEqual(json.loads(dest.read_text()), {"aborted": True})

    def test_stale_request_for_new_child_is_archived_as_aborted(self):
        self.run_cli("init", "--default", "personal")
        stale = supervisor.request_path(424242)
        stale.parent.mkdir(parents=True)
        stale.write_text(json.dumps(request("OLD")))
        proc = mock.Mock(pid=424242)
        sup = supervisor.Supervisor("personal", [])
        with mock.patch.object(supervisor.subprocess, "Popen", return_value=proc), \
                mock.patch.object(supervisor.Supervisor, "wait", return_value=0):
            self.assertEqual(sup.spawn([], {}), (424242, 0))
        self.assertFalse(stale.exists())
        [done] = supervisor.done_dir().iterdir()
        self.assertEqual(json.loads(done.read_text()), {**request("OLD"), "aborted": True})


class SupervisorProcessTests(ProfileCase):
    def setUp(self):
        super().setUp()
        fake_dir = self.tmp / "fake"
        fake_dir.mkdir()
        fake = fake_dir / "claude"
        fake.write_text(FAKE.replace("@PYTHON@", sys.executable))
        fake.chmod(0o755)
        self.log = self.tmp / "log.jsonl"
        self.events = self.tmp / "events.jsonl"
        self.plan = self.tmp / "plan.json"
        os.environ["PATH"] = f"{self.bin}:{fake_dir}:/usr/bin:/bin"
        os.environ.update(FAKE_LOG=str(self.log), FAKE_PLAN=str(self.plan), FAKE_EVENTS=str(self.events),
                          FAKE_STATE=str(self.state))
        self.run_cli("init", "--default", "personal")
        self.run_cli("add", "work")
        self.work_dir = str(self.home / ".claude-work")
        self.procs = []
        self.fds = []
        self.addCleanup(self._reap)

    def _reap(self):
        for fd in self.fds:
            os.close(fd)
        for p in self.procs:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait(5)
        left = []
        for pid in [r["pid"] for r in self.records()]:
            end = time.monotonic() + 5
            while alive(pid) and time.monotonic() < end:
                time.sleep(0.05)
            if alive(pid):
                left.append(pid)
                os.kill(pid, signal.SIGKILL)
        self.assertEqual(left, [], "fake claude processes left running")

    def records(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def start(self, name, *args, plan, env=None, cwd=None, preexec=_default_signals, tty=False):
        self.plan.write_text(json.dumps(plan))
        e = dict(os.environ, **(env or {}))
        io = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
        if tty:
            master, slave = os.openpty()
            self.fds.append(master)
            io = {"stdin": slave, "stdout": slave, "stderr": slave}
        p = subprocess.Popen([sys.executable, str(BIN / "claude-profile"), "run", name, "--", *args],
                             env=e, cwd=cwd, text=True, start_new_session=True, preexec_fn=preexec, **io)
        if tty:
            os.close(slave)
        self.procs.append(p)
        return p

    def finish(self, p):
        try:
            out, err = p.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
            self.fail("supervisor did not exit in time")
        return p.returncode, out or "", err or ""

    def done_files(self):
        d = self.state / "switch" / "done"
        return sorted(d.iterdir()) if d.exists() else []

    def test_exit_code_and_verbatim_args(self):
        cwd = self.tmp / "my cwd"
        cwd.mkdir()
        args = ["a b", "--", "x", "", "--resume", "keep"]
        p = self.start("work", *args, plan=[{"exit": 42}], cwd=cwd)
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 42, err)
        [rec] = self.records()
        self.assertEqual(rec["argv"], args)
        self.assertEqual(rec["cwd"], str(cwd.resolve()))
        self.assertEqual(rec["ppid"], p.pid)
        self.assertEqual(rec["env"], {"CLAUDE_CONFIG_DIR": self.work_dir,
                                      "CLAUDE_PROFILES_SUPERVISOR_PID": str(p.pid),
                                      "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": None})

    def test_default_profile_runs_without_config_dir(self):
        p = self.start("personal", "--version", plan=[{"exit": 0}], env={"CLAUDE_CONFIG_DIR": self.work_dir})
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 0, err)
        [rec] = self.records()
        self.assertEqual(rec["argv"], ["--version"])
        self.assertIsNone(rec["env"]["CLAUDE_CONFIG_DIR"])
        self.assertEqual(rec["env"]["CLAUDE_PROFILES_SUPERVISOR_PID"], str(p.pid))

    def test_exit_by_signal(self):
        for sig in (signal.SIGUSR1, signal.SIGKILL):
            with self.subTest(sig=sig):
                self.log.unlink(missing_ok=True)
                rc, _, err = self.finish(self.start("work", plan=[{"kill": int(sig)}]))
                self.assertEqual(rc, 128 + sig, err)
                self.assertEqual(len(self.records()), 1)

    def test_relaunch_by_request_to_default_profile(self):
        cwd = self.tmp / "cwd"
        cwd.mkdir()
        req = request("S1", "personal", "Continue now", switched=["a1"], failed=["b2"])
        args = ["--add-dir", "a", "b", "--resume", "old", "-c", "--model", "opus", "original prompt"]
        p = self.start("work", *args, plan=[{"request": req}, {"exit": 5}], cwd=cwd,
                       env={"CLAUDE_PROFILES_SWITCH_FALLBACK_S": "0"})
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 5, err)
        first, second = self.records()
        self.assertEqual(first["argv"], args)
        self.assertEqual(first["env"]["CLAUDE_CONFIG_DIR"], self.work_dir)
        self.assertIsNone(first["env"]["CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"])
        self.assertEqual(second["argv"], ["--resume", "S1", "--add-dir", "a", "b", "--model", "opus", "Continue now"])
        self.assertEqual(second["argv"].count("--resume"), 1)
        self.assertEqual(second["env"], {"CLAUDE_CONFIG_DIR": None,
                                         "CLAUDE_PROFILES_SUPERVISOR_PID": str(p.pid),
                                         "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1"})
        self.assertEqual(second["cwd"], first["cwd"])
        self.assertEqual(second["ppid"], p.pid)
        self.assertIn("resuming session S1 on profile personal (sub-agents: 1 switched, 1 failed: b2)", err)
        self.assertFalse((self.state / "switch" / f"{first['pid']}.json").exists())
        [done] = self.done_files()
        self.assertRegex(done.name, r"^S1-\d+\.json$")
        self.assertEqual(json.loads(done.read_text()), req)

    def test_relaunch_by_request_to_other_profile(self):
        (self.home / ".claude-work" / "skills").unlink()
        req = request("S2", "work", frm="personal")
        p = self.start("personal", "hi", plan=[{"request": req}, {"exit": 0}],
                       env={"CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "0"})
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 0, err)
        first, second = self.records()
        self.assertIsNone(first["env"]["CLAUDE_CONFIG_DIR"])
        self.assertEqual(first["env"]["CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"], "0")
        self.assertEqual(second["argv"], ["--resume", "S2"])
        self.assertEqual(second["env"], {"CLAUDE_CONFIG_DIR": self.work_dir,
                                         "CLAUDE_PROFILES_SUPERVISOR_PID": str(p.pid),
                                         "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1"})
        self.assertTrue((self.home / ".claude-work" / "skills").is_symlink())
        self.assertIn("(sub-agents: 0 switched, 0 failed)", err)
        self.assertEqual(len(self.done_files()), 1)

    def test_request_for_foreign_pid_is_ignored(self):
        p = self.start("work", plan=[{"request": request(), "foreign": True, "exit": 3}, {"exit": 99}])
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 3, err)
        self.assertEqual(len(self.records()), 1)
        self.assertTrue((self.state / "switch" / f"{p.pid}.json").exists())
        self.assertEqual(self.done_files(), [])

    def _forwarded(self, sig, with_request):
        step = {"sleep": 30}
        if with_request:
            step["request"] = request("S7", "personal", "Continue now")
        p = self.start("work", plan=[step, {"exit": 0}])
        wait_for(lambda: len(self.records()) == 1, what="fake claude start")
        child = self.records()[0]["pid"]
        os.kill(p.pid, sig)
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 128 + sig, err)
        self.assertEqual(len(self.records()), 1)
        wait_for(lambda: not alive(child), what="child exit")
        self.assertFalse((self.state / "switch" / f"{child}.json").exists())
        return self.done_files()

    def test_sigterm_forwarded_without_relaunch(self):
        [done] = self._forwarded(signal.SIGTERM, True)
        data = json.loads(done.read_text())
        self.assertIs(data["aborted"], True)
        self.assertEqual(data["session_id"], "S7")
        self.assertRegex(done.name, r"^S7-\d+\.json$")

    def test_sighup_forwarded_without_relaunch(self):
        [done] = self._forwarded(signal.SIGHUP, True)
        self.assertIs(json.loads(done.read_text())["aborted"], True)

    def test_sigterm_without_request(self):
        self.assertEqual(self._forwarded(signal.SIGTERM, False), [])

    def test_child_sees_default_signal_dispositions(self):
        rc, _, err = self.finish(self.start("work", plan=[{"exit": 0}]))
        self.assertEqual(rc, 0, err)
        sigs = self.records()[0]["signals"]
        self.assertIn("default_int_handler", sigs["SIGINT"])
        self.assertIn("SIG_DFL", sigs["SIGTERM"])
        self.assertIn("SIG_DFL", sigs["SIGHUP"])

    def test_sigint_ignored_at_start_stays_ignored(self):
        rc, _, err = self.finish(self.start("work", plan=[{"exit": 0}], preexec=_ignore_sigint))
        self.assertEqual(rc, 0, err)
        self.assertIn("SIG_IGN", self.records()[0]["signals"]["SIGINT"])

    def test_sigint_spares_supervisor_and_kills_child(self):
        p = self.start("work", plan=[{"sleep": 30}, {"exit": 0}])
        wait_for(lambda: len(self.records()) == 1, what="fake claude start")
        child = self.records()[0]["pid"]
        os.kill(p.pid, signal.SIGINT)
        time.sleep(0.5)
        self.assertIsNone(p.poll())
        self.assertTrue(alive(child))
        os.killpg(p.pid, signal.SIGINT)
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 128 + signal.SIGINT, err)
        self.assertEqual(len(self.records()), 1)

    def test_ctrl_z_stops_supervisor_and_resumes(self):
        p = self.start("work", plan=[{"stop": True, "exit": 0}], tty=True)
        wait_for(lambda: len(self.records()) == 1, what="fake claude start")
        child = self.records()[0]["pid"]
        wait_for(lambda: stat(p.pid).startswith("T"), what="supervisor stopped")
        self.assertTrue(stat(child).startswith("T"), stat(child))
        time.sleep(0.3)
        self.assertTrue(stat(p.pid).startswith("T"), stat(p.pid))
        self.assertFalse(self.events.exists())
        os.kill(p.pid, signal.SIGCONT)
        rc, _, _ = self.finish(p)
        self.assertEqual(rc, 0)
        self.assertEqual([json.loads(x) for x in self.events.read_text().splitlines()], [{"resumed": child}])
        self.assertEqual(len(self.records()), 1)

    def _binding(self, sid):
        path = self.state / "rotation" / f"{sid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"session_id": sid, "profiles": ["work", "personal"],
                                    "last_target": "personal", "last_switch_at": "2026-12-18T10:00:00+00:00"}))
        return path

    def _sessions(self):
        path = self.state / "sessions.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def test_early_failure_after_switch_falls_back_to_previous_profile(self):
        binding = self._binding("S1")
        req = request("S1", "personal", "Continue now", frm="work")
        p = self.start("work", "--model", "opus", "hi",
                       plan=[{"request": req}, {"exit": 5}, {"exit": 0}])
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 0, err)
        first, second, third = self.records()
        self.assertIsNone(second["env"]["CLAUDE_CONFIG_DIR"])
        self.assertEqual(third["argv"], ["--resume", "S1", "--model", "opus",
                                         "Relaunching on the personal profile failed; the session was resumed on the"
                                         " previous profile work. Continue now"])
        self.assertEqual(third["env"], {"CLAUDE_CONFIG_DIR": self.work_dir,
                                        "CLAUDE_PROFILES_SUPERVISOR_PID": str(p.pid),
                                        "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1"})
        self.assertEqual(third["ppid"], p.pid)
        self.assertEqual(self._sessions()[-1]["session_id"], "S1")
        self.assertEqual(self._sessions()[-1]["profile"], "work")
        self.assertEqual(json.loads(binding.read_text())["last_target"], "work")
        log = (self.state / "switch" / "S1.log").read_text()
        self.assertIn("supervisor fallback", log)
        self.assertIn("previous profile work", log)
        self.assertIn("claude exited with code 5", err)
        self.assertIn("resuming session S1 on the previous profile work", err)

    def test_fallback_prompt_names_the_previous_profile_and_keeps_sub_agent_part(self):
        sub = switch.PROMPT_SUBAGENTS.format(target="personal")
        ids = switch.PROMPT_FALLBACK.format(ids="a2")
        head = ("Relaunching on the personal profile failed; the session was resumed on the previous profile work.")
        for prompt, expected in (
                (sub + " " + ids, head + sub[sub.index(".") + 1:] + " " + ids),
                (switch.PROMPT_CONTINUE.format(target="personal"), head + " Continue from where you stopped."),
                ("", "")):
            last = {"session_id": "S1", "target": "personal", "from": "work", "prompt": prompt}
            self.assertEqual(supervisor.fallback_prompt(last), expected)

    def test_fallback_relaunch_argv_carries_the_fallback_prompt(self):
        sub = switch.PROMPT_SUBAGENTS.format(target="personal") + " " + switch.PROMPT_FALLBACK.format(ids="a2")
        p = self.start("work", "--model", "opus",
                       plan=[{"request": request("S1", "personal", sub, frm="work")}, {"exit": 5}, {"exit": 0}])
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 0, err)
        first, second, third = self.records()
        self.assertEqual(second["argv"][-1], sub)
        prompt = third["argv"][-1]
        self.assertTrue(prompt.startswith("Relaunching on the personal profile failed; the session was resumed on"
                                          " the previous profile work."), prompt)
        self.assertIn("herdr-agent wait <id>", prompt)
        self.assertIn(switch.PROMPT_FALLBACK.format(ids="a2"), prompt)
        self.assertNotIn("Session relaunched on the personal profile", prompt)

    def test_second_early_failure_does_not_fall_back_again(self):
        p = self.start("work", plan=[{"request": request("S1", "personal", frm="work")}, {"exit": 5}, {"exit": 6},
                                     {"exit": 0}])
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 6, err)
        self.assertEqual(len(self.records()), 3)
        self.assertEqual(err.count("previous profile"), 1)

    def test_late_failure_after_switch_exits_normally(self):
        binding = self._binding("S1")
        p = self.start("work", plan=[{"request": request("S1", "personal", frm="work")},
                                     {"sleep": 0.6, "exit": 5}, {"exit": 0}],
                       env={"CLAUDE_PROFILES_SWITCH_FALLBACK_S": "0.3"})
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 5, err)
        self.assertEqual(len(self.records()), 2)
        self.assertNotIn("previous profile", err)
        self.assertEqual(json.loads(binding.read_text())["last_target"], "personal")
        self.assertFalse((self.state / "switch" / "S1.log").exists())

    def test_clean_exit_after_switch_does_not_fall_back(self):
        p = self.start("work", plan=[{"request": request("S1", "personal", frm="work")}, {"exit": 0}, {"exit": 9}])
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.records()), 2)
        self.assertNotIn("previous profile", err)

    def test_early_failure_without_switch_does_not_fall_back(self):
        p = self.start("work", plan=[{"exit": 5}, {"exit": 0}])
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 5, err)
        self.assertEqual(len(self.records()), 1)

    def test_user_signal_after_switch_does_not_fall_back(self):
        p = self.start("work", plan=[{"request": request("S1", "personal", frm="work")}, {"sleep": 30}, {"exit": 0}])
        wait_for(lambda: len(self.records()) == 2, what="relaunched claude start")
        os.kill(p.pid, signal.SIGTERM)
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 128 + signal.SIGTERM, err)
        self.assertEqual(len(self.records()), 2)
        self.assertNotIn("previous profile", err)

    def test_unknown_profile(self):
        p = self.start("ghost", plan=[{"exit": 0}])
        rc, _, err = self.finish(p)
        self.assertEqual(rc, 2)
        self.assertIn("no profile ghost", err)
        self.assertEqual(self.records(), [])

    def test_usage(self):
        _, err = self.run_cli("run", code=2)
        self.assertIn("usage: claude-profile run <name>", err)
        self.run_cli("run", "--", "x", code=2)


if __name__ == "__main__":
    unittest.main()
