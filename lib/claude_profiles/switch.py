from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import rotation, sessions
from .config import PACKAGE_ROOT, Config, command_path, home, load, real
from .supervisor import DISABLE_DIALOG_ENV, SUPERVISOR_PID_ENV, relaunch_args, request_path, switch_dir
from .util import CliError, write_json

JOB_ENV = "CLAUDE_PROFILES_SWITCH_JOB"
TERM_WAIT_ENV = "CLAUDE_PROFILES_SWITCH_TERM_WAIT"
LOCK_WAIT_ENV = "CLAUDE_PROFILES_SWITCH_LOCK_WAIT"
HERDR_TIMEOUT_ENV = "CLAUDE_PROFILES_SWITCH_HERDR_TIMEOUT"
CHECK_TIMEOUT_ENV = "CLAUDE_PROFILES_SWITCH_CHECK_TIMEOUT"
DEFAULTS = {TERM_WAIT_ENV: 15.0, LOCK_WAIT_ENV: 10.0, HERDR_TIMEOUT_ENV: 3600.0, CHECK_TIMEOUT_ENV: 60.0}
SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RESULT_KEYS = ("switched", "skipped", "failed", "untrusted")
HERDR_AGENT_CACHE = ("plugins", "cache", "herdr-agents", "herdr-agents")
HERDR_AGENT_BIN = ("skills", "herdr-agent", "bin", "herdr-agent")
PROMPT_CONTINUE = "Continue from where you stopped. The session was switched to the {target} profile."
PROMPT_SUBAGENTS = ("Session relaunched on the {target} profile. For each live sub-agent listed in the session context "
                    "run herdr-agent wait <id> in the background; for one whose status is api_error run herdr-agent "
                    "send <id> --prompt continue --wait in the background instead. Then continue.")
POLL = 0.1


class Refusal(Exception):
    def __init__(self, msg: str, code: int = 3, job: dict | None = None):
        super().__init__(msg)
        self.code = code
        self.job = job


def wait_setting(name: str, env=None) -> float:
    env = os.environ if env is None else env
    try:
        value = float(env.get(name, ""))
    except ValueError:
        return DEFAULTS[name]
    return value if value >= 0 else DEFAULTS[name]


def lock_path(session_id: str) -> Path:
    return switch_dir() / f"{session_id}.lock"


def log_path(session_id: str) -> Path:
    return switch_dir() / f"{session_id}.log"


def _tool(name: str, *fallback: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    return next((p for p in fallback if os.access(p, os.X_OK)), name)


def _run(argv: list[str], timeout: float = 10) -> str | None:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _proc_stat(pid: int) -> str | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        return raw.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        pass
    out = _run([_tool("ps", "/bin/ps"), "-o", "stat=", "-p", str(pid)])
    return out.strip() if out and out.strip() else None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    st = _proc_stat(pid)
    return bool(st) and not st.startswith("Z")


def proc_ppid(pid: int) -> int | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        return int(raw.rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        pass
    out = _run([_tool("ps", "/bin/ps"), "-o", "ppid=", "-p", str(pid)])
    try:
        return int(out.strip()) if out else None
    except ValueError:
        return None


def proc_cwd(pid: int) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        pass
    out = _run([_tool("lsof", "/usr/sbin/lsof", "/usr/bin/lsof"), "-a", "-p", str(pid), "-d", "cwd", "-Fn"])
    for line in (out or "").splitlines():
        if line.startswith("n") and len(line) > 1:
            return line[1:]
    return None


def _darwin_argv(pid: int) -> list[str] | None:
    import ctypes
    import ctypes.util
    import struct

    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        argmax = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(argmax))
        if libc.sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(argmax), ctypes.byref(size), None, 0) != 0:
            return None
        buf = ctypes.create_string_buffer(argmax.value)
        size = ctypes.c_size_t(argmax.value)
        if libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
    except (OSError, AttributeError, TypeError):
        return None
    raw = buf.raw[:size.value]
    if len(raw) < 4:
        return None
    argc = struct.unpack("i", raw[:4])[0]
    rest = raw[4:]
    end = rest.find(b"\0")
    if end < 0:
        return None
    parts = rest[end:].lstrip(b"\0").split(b"\0")
    if argc <= 0 or len(parts) < argc:
        return None
    return [p.decode("utf-8", "surrogateescape") for p in parts[:argc]]


def proc_argv(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        if raw:
            return [p.decode("utf-8", "surrogateescape") for p in raw.rstrip(b"\0").split(b"\0")]
    except OSError:
        pass
    if sys.platform == "darwin":
        argv = _darwin_argv(pid)
        if argv:
            return argv
    out = _run([_tool("ps", "/bin/ps"), "-ww", "-o", "args=", "-p", str(pid)])
    return out.split() if out and out.strip() else None


def claude_args(argv: list[str]) -> list[str]:
    for i, tok in enumerate(argv[:2]):
        if os.path.basename(tok) == "claude" or tok.endswith("/cli.js"):
            return argv[i + 1:]
    return argv[1:]


def trust_file(cfg: Config, name: str) -> Path:
    pdir = cfg.launch_dir(name)
    return (pdir if pdir is not None else home()) / ".claude.json"


def _preapproves_mcp(path: Path) -> bool:
    if (path / ".mcp.json").exists():
        return True
    try:
        data = json.loads((path / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    return data.get("enableAllProjectMcpServers") is True or bool(data.get("enabledMcpjsonServers"))


def is_trusted(cwd, claude_json) -> bool:
    try:
        data = json.loads(Path(claude_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return False

    def accepted(p: Path) -> bool:
        for key in {str(p), real(p)}:
            entry = projects.get(key)
            if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
                return True
        return False

    path = Path(os.path.abspath(str(cwd)))
    if _preapproves_mcp(path):
        return accepted(path)
    return any(accepted(p) for p in (path, *path.parents))


def _version_key(name: str):
    return tuple(int(n) for n in re.findall(r"\d+", name)), name


def _executable(path) -> bool:
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def locate_herdr_agent(env=None, cfg: Config | None = None) -> str | None:
    env = os.environ if env is None else env
    raw = env.get("HERDR_AGENT")
    if raw and _executable(os.path.expanduser(raw)):
        return os.path.expanduser(raw)
    if cfg is None:
        try:
            cfg = load()
        except CliError:
            cfg = Config()
    configured = cfg.herdr_agent()
    if _executable(configured):
        return configured
    cache = cfg.base_dir.joinpath(*HERDR_AGENT_CACHE)
    try:
        versions = sorted((p for p in cache.iterdir() if p.is_dir()), key=lambda p: _version_key(p.name),
                          reverse=True)
    except OSError:
        versions = []
    for ver in versions:
        cand = ver.joinpath(*HERDR_AGENT_BIN)
        if _executable(cand):
            return str(cand)
    return shutil.which("herdr-agent", path=env.get("PATH"))


def herdr_agent_for(env=None, cfg: Config | None = None) -> str | None:
    env = os.environ if env is None else env
    if env.get("HERDR_ENV") != "1":
        return None
    return locate_herdr_agent(env, cfg)


def empty_result() -> dict:
    return {k: [] for k in RESULT_KEYS}


def _result(data, error: str | None = None) -> dict:
    out = empty_result()
    if isinstance(data, dict):
        for k in RESULT_KEYS:
            if isinstance(data.get(k), list):
                out[k] = data[k]
    if error:
        out["error"] = error
    return out


def run_herdr_switch(root_sid: str, config_dir: str, target_name: str | None, check: bool, env=None,
                     agent: str | None = None, timeout: float | None = None) -> tuple[int, dict]:
    env = dict(os.environ if env is None else env)
    if agent is None:
        agent = herdr_agent_for(env)
    if not agent:
        return 0, empty_result()
    argv = [agent, "switch-profile", "--root", root_sid, "--config-dir", config_dir or ""]
    if target_name:
        argv += ["--target-name", target_name]
    if check:
        argv.append("--check")
    argv.append("--json")
    if timeout is None:
        timeout = wait_setting(CHECK_TIMEOUT_ENV if check else HERDR_TIMEOUT_ENV, env)
    try:
        r = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, _result(None, f"herdr-agent switch-profile timed out after {timeout:g}s")
    except OSError as e:
        return 127, _result(None, f"cannot run {agent}: {e}")
    try:
        data = json.loads(r.stdout)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        err = (r.stderr or r.stdout or "").strip()[-500:] or "no JSON output"
        return (r.returncode if r.returncode >= 2 else 65), _result(None, err)
    if r.returncode >= 2:
        return r.returncode, _result(data, (r.stderr or "").strip()[-500:] or f"exit code {r.returncode}")
    return r.returncode, _result(data)


def _ids(items) -> list[str]:
    out = []
    for item in items or []:
        if isinstance(item, dict) and item.get("id") is not None:
            out.append(str(item["id"]))
        elif isinstance(item, (str, int)):
            out.append(str(item))
    return out


def choose_prompt(target: str, switched: list, cont: bool) -> str:
    if switched:
        return PROMPT_SUBAGENTS.format(target=target)
    if cont:
        return PROMPT_CONTINUE.format(target=target)
    return ""


def lock_holder(session_id: str) -> int | None:
    try:
        data = json.loads(lock_path(session_id).read_text(encoding="utf-8"))
        pid = data.get("pid") if isinstance(data, dict) else None
        return pid if isinstance(pid, int) and pid > 0 else None
    except (OSError, ValueError):
        return None


def lock_busy(session_id: str) -> int | None:
    if not os.path.lexists(lock_path(session_id)):
        return None
    holder = lock_holder(session_id)
    return holder if holder and pid_alive(holder) else None


def acquire_lock(session_id: str, pid: int) -> bool:
    path = lock_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            if lock_busy(session_id):
                return False
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(fd, "w") as f:
            json.dump({"pid": pid}, f)
        return True
    return False


def set_lock_owner(session_id: str, pid: int) -> None:
    write_json(lock_path(session_id), {"pid": pid})


def release_lock(session_id: str, pid: int) -> bool:
    if lock_holder(session_id) != pid:
        return False
    try:
        lock_path(session_id).unlink()
    except FileNotFoundError:
        pass
    return True


def log(session_id: str, msg: str) -> None:
    path = log_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().isoformat(timespec="seconds")
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{stamp} [{os.getpid()}] {msg}\n")


def detect_transport(pid: int, env=None) -> dict | None:
    env = os.environ if env is None else env
    sup = env.get(SUPERVISOR_PID_ENV, "")
    herdr = shutil.which("herdr", path=env.get("PATH"))
    if sup.isdigit() and proc_ppid(pid) == int(sup):
        return {"transport": "supervisor", "supervisor_pid": int(sup)}
    if env.get("HERDR_ENV") == "1" and env.get("HERDR_PANE_ID") and herdr:
        return {"transport": "herdr-pane", "pane_id": env["HERDR_PANE_ID"], "herdr": herdr}
    return None


def precheck(target: str, session_id: str, pid_raw: str, cont: bool, env=None) -> dict:
    env = dict(os.environ if env is None else env)
    if not session_id or not SID_RE.match(session_id):
        raise Refusal(f"bad session id {session_id!r}", 3)
    if not pid_raw or not str(pid_raw).isdigit() or int(pid_raw) <= 1:
        raise Refusal(f"bad process id {pid_raw!r}", 3)
    pid = int(pid_raw)
    job = {"session_id": session_id, "target": target, "from": "", "pid": pid, "continue": bool(cont),
           "transport": "", "subagents": 0}
    try:
        cfg = load()
    except CliError as e:
        _refuse(job, str(e))
    cur = cfg.current(env)
    job["from"] = cur["name"]
    if not cfg.known(target):
        _refuse(job, f"no profile {target}")
    if target == cur["name"] or real(cfg.profile_dir(target)) == real(cur["config_dir"]):
        _refuse(job, f"the session is already on profile {target}")
    if not pid_alive(pid):
        _refuse(job, f"process {pid} is not running")
    transport = detect_transport(pid, env)
    if transport is None:
        _refuse(job, f"Start the session with {cur['name']}-claude to use /switch-profile.")
    job.update(transport)
    if job["transport"] == "herdr-pane":
        argv = proc_argv(pid)
        if not argv:
            _refuse(job, f"cannot read the arguments of process {pid}")
        job["argv"] = argv
    cwd = proc_cwd(pid) or os.getcwd()
    job["cwd"] = cwd
    if not is_trusted(cwd, trust_file(cfg, target)):
        _refuse(job, f"{cwd} is not trusted in profile {target}; run {target}-claude there once and accept "
                     f"the trust dialog")
    holder = lock_busy(session_id)
    if holder:
        _refuse(job, f"a switch of session {session_id} is already running (pid {holder})")
    launch_dir = cfg.launch_dir(target)
    job["config_dir"] = str(launch_dir) if launch_dir is not None else ""
    job["from_dir"] = str(cur["config_dir"])
    job["target_dir"] = str(cfg.profile_dir(target))
    agent = herdr_agent_for(env, cfg) or ""
    job["herdr_agent"] = agent
    if agent:
        code, data = run_herdr_switch(session_id, job["config_dir"], target, True, env, agent)
        if data.get("untrusted"):
            _refuse(job, f"sub-agent folders are not trusted in profile {target}: "
                         f"{', '.join(str(u) for u in data['untrusted'])}; run {target}-claude there once and "
                         f"accept the trust dialog")
        if code != 0 or data.get("error"):
            _refuse(job, f"herdr-agent switch-profile --check failed (exit {code}): "
                         f"{data.get('error') or 'see herdr-agent'}")
        job["subagents"] = len(data["switched"])
    return job


def _refuse(job: dict, msg: str, code: int = 3):
    raise Refusal(msg, code, job)


def start_worker(job: dict, env=None) -> int:
    env = dict(os.environ if env is None else env)
    sid = job["session_id"]
    if not acquire_lock(sid, os.getpid()):
        _refuse(job, f"a switch of session {sid} is already running")
    try:
        log(sid, f"switch requested: {job['from']} -> {job['target']} (pid {job['pid']}, {job['transport']}, "
                 f"{job['subagents']} sub-agents)")
        with open(log_path(sid), "a", encoding="utf-8") as err:
            proc = subprocess.Popen(
                [sys.executable, str(PACKAGE_ROOT / "bin" / "claude-profile"), "switch-worker", sid],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, close_fds=True,
                start_new_session=True, env={**env, JOB_ENV: json.dumps(job)})
    except OSError as e:
        release_lock(sid, os.getpid())
        _refuse(job, f"cannot start the switch worker: {e}", 1)
    set_lock_owner(sid, proc.pid)
    return proc.pid


def cmd_switch(target: str, session_id: str, pid_raw: str, cont: bool, as_json: bool, env=None) -> int:
    out = {"ok": False, "target": target or "", "from": "", "transport": "", "subagents": 0}
    try:
        job = precheck(target, session_id, pid_raw, cont, env)
        previous = rotation.note_switch(session_id, target)
        try:
            start_worker(job, env)
        except Refusal:
            rotation.revert_switch(session_id, previous)
            raise
    except Refusal as e:
        job = e.job or {}
        out.update({"from": job.get("from", ""), "transport": job.get("transport", ""), "error": str(e)})
        if as_json:
            print(json.dumps(out), flush=True)
        else:
            print(f"claude-profile: {e}", file=sys.stderr)
        return e.code
    out.update({"ok": True, "from": job["from"], "transport": job["transport"], "subagents": job["subagents"]})
    if as_json:
        print(json.dumps(out), flush=True)
    else:
        print(f"switching session {session_id} from {job['from']} to {target} ({job['transport']}, "
              f"{job['subagents']} sub-agents)", flush=True)
    return 0


class Worker:
    def __init__(self, job: dict, env=None):
        self.job = job
        self.env = dict(os.environ if env is None else env)
        self.env.pop(JOB_ENV, None)
        self.sid = job["session_id"]
        self.pid = int(job["pid"])
        self.term_wait = wait_setting(TERM_WAIT_ENV, self.env)

    def log(self, msg: str) -> None:
        log(self.sid, msg)

    def claim(self) -> bool:
        end = time.monotonic() + wait_setting(LOCK_WAIT_ENV, self.env)
        me = os.getpid()
        while True:
            holder = lock_holder(self.sid)
            if holder == me:
                return True
            if time.monotonic() >= end:
                self.log(f"lock {lock_path(self.sid)} is held by {holder}, not by this worker; nothing done")
                return False
            time.sleep(POLL)

    def run(self) -> int:
        if not self.claim():
            return 1
        try:
            return self.switch()
        except Exception:
            self.log("worker failed:\n" + traceback.format_exc().rstrip())
            return 1
        finally:
            release_lock(self.sid, os.getpid())
            self.log("lock released")

    def switch(self) -> int:
        job = self.job
        target = job["target"]
        copied = sessions.copy_session_data(self.sid, job["from_dir"], job["target_dir"])
        self.log(f"copied {len(copied)} per-session files from {job['from_dir']} to {job['target_dir']}")
        sessions.record(self.sid, target)
        self.log(f"session {self.sid} recorded as {target}")
        code, data = run_herdr_switch(self.sid, job["config_dir"], target, False, self.env,
                                      job.get("herdr_agent") or "")
        switched, failed = _ids(data["switched"]), _ids(data["failed"])
        if code not in (0, 1) or data.get("error"):
            self.log(f"herdr-agent switch-profile failed (exit {code}): {data.get('error', '')}; "
                     f"the root session is left on {job['from']}")
            sessions.record(self.sid, job["from"])
            return 2
        self.log(f"sub-agents: {len(switched)} switched {switched}, {len(failed)} failed {data['failed']}, "
                 f"{len(data['skipped'])} skipped")
        prompt = choose_prompt(target, switched, bool(job.get("continue")))
        if job["transport"] == "supervisor":
            rc = self.via_supervisor(switched, failed, prompt)
        else:
            rc = self.via_herdr_pane(prompt)
        if rc != 0:
            sessions.record(self.sid, job["from"])
            self.log(f"root relaunch did not happen (exit {rc}); session {self.sid} re-recorded as {job['from']}")
        return rc

    def request(self, switched: list[str], failed: list[str], prompt: str) -> dict:
        return {"version": 1, "session_id": self.sid, "target": self.job["target"],
                "config_dir": self.job["config_dir"], "from": self.job["from"], "continue": bool(prompt),
                "prompt": prompt, "requested_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "subagents": {"switched": switched, "failed": failed}}

    def supervised(self) -> bool:
        if not pid_alive(self.pid):
            return False
        ppid = proc_ppid(self.pid)
        if ppid != self.job["supervisor_pid"]:
            self.log(f"process {self.pid} has parent {ppid}, not the supervisor {self.job['supervisor_pid']}; "
                     f"not sending SIGTERM")
            return False
        return True

    def wait_gone(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while pid_alive(self.pid):
            if time.monotonic() >= end:
                return False
            time.sleep(POLL)
        return True

    def terminate(self, still_ours) -> bool:
        for attempt in (1, 2):
            if not pid_alive(self.pid):
                self.log(f"process {self.pid} exited")
                return True
            if not still_ours():
                return False
            self.log(f"SIGTERM {self.pid} ({attempt}/2)")
            os.kill(self.pid, signal.SIGTERM)
            if self.wait_gone(self.term_wait):
                self.log(f"process {self.pid} exited")
                return True
        self.log(f"error: process {self.pid} is still running after two SIGTERMs; giving up")
        return False

    def via_supervisor(self, switched: list[str], failed: list[str], prompt: str) -> int:
        if not self.supervised():
            if not pid_alive(self.pid):
                self.log(f"process {self.pid} is gone; the root session is not relaunched")
            return 3
        path = request_path(self.pid)
        write_json(path, self.request(switched, failed, prompt))
        self.log(f"wrote {path}")
        if self.terminate(self.supervised):
            return 0
        if path.exists():
            path.unlink()
            self.log(f"removed {path}")
        return 3

    def via_herdr_pane(self, prompt: str) -> int:
        job = self.job
        argv = job.get("argv") or []

        def same_process() -> bool:
            if proc_argv(self.pid) != argv:
                self.log(f"process {self.pid} is no longer the root claude; not sending SIGTERM")
                return False
            return True

        if not argv or not self.terminate(same_process):
            return 3
        cmd = pane_command(job["target"], self.sid, claude_args(argv), prompt, job.get("cwd", ""))
        self.log(f"herdr pane run {job['pane_id']} {cmd}")
        try:
            r = subprocess.run([job["herdr"], "pane", "run", job["pane_id"], cmd], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, env=self.env, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            self.log(f"error: herdr pane run failed: {e}")
            return 4
        if r.returncode != 0:
            self.log(f"error: herdr pane run exited {r.returncode}: {(r.stderr or r.stdout).strip()[-500:]}")
            return 4
        return 0


def pane_command(target: str, session_id: str, args: list[str], prompt: str, cwd: str) -> str:
    launcher = command_path(target)
    cmd = str(launcher) if os.access(launcher, os.X_OK) else f"{target}-claude"
    parts = [f"{DISABLE_DIALOG_ENV}=1", shlex.quote(cmd), *map(shlex.quote, relaunch_args(args, session_id, prompt))]
    line = " ".join(parts)
    return f"cd {shlex.quote(cwd)} && {line}" if cwd else line


def run_worker(session_id: str, env=None) -> int:
    env = os.environ if env is None else env
    try:
        job = json.loads(env.get(JOB_ENV) or "null")
    except ValueError:
        job = None
    if not isinstance(job, dict) or job.get("session_id") != session_id or not SID_RE.match(session_id or ""):
        print(f"claude-profile: switch-worker needs the job from `claude-profile switch` ({JOB_ENV})",
              file=sys.stderr)
        return 2
    return Worker(job, env).run()
