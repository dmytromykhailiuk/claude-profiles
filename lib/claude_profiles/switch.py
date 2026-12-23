from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import auth, rotation, sessions
from .config import PACKAGE_ROOT, Config, command_path, home, load, real
from .supervisor import DISABLE_DIALOG_ENV, SUPERVISOR_PID_ENV, relaunch_args, request_path, switch_dir
from .util import CliError, atomic_write, same_link, write_json

JOB_ENV = "CLAUDE_PROFILES_SWITCH_JOB"
TERM_WAIT_ENV = "CLAUDE_PROFILES_SWITCH_TERM_WAIT"
LOCK_WAIT_ENV = "CLAUDE_PROFILES_SWITCH_LOCK_WAIT"
HERDR_TIMEOUT_ENV = "CLAUDE_PROFILES_SWITCH_HERDR_TIMEOUT"
CHECK_TIMEOUT_ENV = "CLAUDE_PROFILES_SWITCH_CHECK_TIMEOUT"
HERDR_GRACE_ENV = "CLAUDE_PROFILES_SWITCH_HERDR_GRACE"
WORKING_ROTATION_ENV = "CLAUDE_PROFILES_SWITCH_WORKING_ROTATION_S"
WORKING_MANUAL_ENV = "CLAUDE_PROFILES_SWITCH_WORKING_MANUAL_S"
HERDR_BUSY_ENV = "CLAUDE_PROFILES_SWITCH_HERDR_BUSY_S"
DEFAULTS = {TERM_WAIT_ENV: 15.0, LOCK_WAIT_ENV: 10.0, HERDR_TIMEOUT_ENV: 7200.0, CHECK_TIMEOUT_ENV: 60.0,
            HERDR_GRACE_ENV: 60.0, WORKING_ROTATION_ENV: 30.0, WORKING_MANUAL_ENV: 300.0,
            HERDR_BUSY_ENV: 300.0}
SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RESULT_KEYS = ("switched", "skipped", "failed", "untrusted", "live")
AUTH_ENV_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
HOLD_FLAG = "--hold-pid"
HERDR_REFUSED_HOLD = 8
HERDR_REFUSED_LEGACY = 3
HERDR_AGENT_CACHE = ("plugins", "cache", "herdr-agents", "herdr-agents")
HERDR_AGENT_BIN = ("skills", "herdr-agent", "bin", "herdr-agent")
PROMPT_CONTINUE = "Continue from where you stopped. The session was switched to the {target} profile."
PROMPT_SUBAGENTS = ("Session relaunched on the {target} profile. For each live sub-agent listed in the session context "
                    "run herdr-agent wait <id> --close in the background; for one whose status is api_error run herdr-agent "
                    "send <id> --prompt continue --wait --close in the background instead. Then continue.")
PROMPT_FALLBACK = "These sub-agents could not be switched and still run on the previous profile: {ids}."
PROMPT_DEAD = ("These sub-agents could not be relaunched; resume them by hand with claude --resume <session id>: "
               "{ids}.")
POLL = 0.1
PANE_POLL = 0.5
HERDR_BUSY_POLL = 2.0


class Refusal(Exception):
    def __init__(self, msg: str, code: int = 3, job: dict | None = None, retryable: bool = False):
        super().__init__(msg)
        self.code = code
        self.job = job
        self.retryable = retryable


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


def _projects(claude_json) -> dict | None:
    try:
        data = json.loads(Path(claude_json).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    projects = data.get("projects") if isinstance(data, dict) else None
    return projects if isinstance(projects, dict) else None


def _accepted(projects: dict, path: Path) -> bool:
    for key in {str(path), real(path)}:
        entry = projects.get(key)
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            return True
    return False


def is_trusted(cwd, claude_json) -> bool:
    projects = _projects(claude_json)
    if projects is None:
        return False
    path = Path(os.path.abspath(str(cwd)))
    if _preapproves_mcp(path):
        return _accepted(projects, path)
    return any(_accepted(projects, p) for p in (path, *path.parents))


def trusted_parent(cwd, claude_json) -> Path | None:
    projects = _projects(claude_json)
    if projects is None:
        return None
    user_home = real(home())
    return next((p for p in Path(real(cwd)).parents if real(p) != user_home and _accepted(projects, p)), None)


def grant_trust(claude_json, cwd, attempts: int = 2) -> bool:
    path = Path(real(claude_json))
    key = str(real(cwd))
    for _ in range(attempts):
        try:
            before = os.stat(path)
            data = json.loads(path.read_text(encoding="utf-8"))
            projects = data.setdefault("projects", {}) if isinstance(data, dict) else None
            entry = projects.setdefault(key, {}) if isinstance(projects, dict) else None
            if not isinstance(entry, dict):
                return False
            if entry.get("hasTrustDialogAccepted") is True:
                return is_trusted(cwd, path)
            entry["hasTrustDialogAccepted"] = True
            backup = Path(f"{path}.claude-profiles.bak")
            if not backup.exists():
                shutil.copy2(path, backup)

            def unchanged() -> bool:
                now = os.stat(path)
                return (now.st_mtime_ns, now.st_size) == (before.st_mtime_ns, before.st_size)

            if atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False), stat.S_IMODE(before.st_mode),
                            unchanged):
                return is_trusted(cwd, path)
        except (OSError, ValueError):
            return False
    return False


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
        if not isinstance(data.get("live"), list):
            out["live"] = _ids(out["switched"]) + _ids(out["failed"])
    if error:
        out["error"] = error
    return out


def _soft_run(argv: list[str], env: dict, timeout: float, grace: float):
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err, None
    except subprocess.TimeoutExpired:
        proc.terminate()
    try:
        out, err = proc.communicate(timeout=grace)
        return proc.returncode, out, err, "SIGTERM"
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        return proc.returncode, out, err, "SIGKILL"


def run_herdr_switch(root_sid: str, config_dir: str, target_name: str | None, check: bool, env=None,
                     agent: str | None = None, timeout: float | None = None, hold_pid: int | None = None,
                     working_timeout: float | None = None) -> tuple[int, dict]:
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
    if hold_pid is not None:
        argv += [HOLD_FLAG, str(hold_pid)]
    if working_timeout is not None:
        argv += ["--working-timeout", f"{working_timeout:g}"]
    argv.append("--json")
    if timeout is None:
        timeout = wait_setting(CHECK_TIMEOUT_ENV if check else HERDR_TIMEOUT_ENV, env)
    try:
        code, stdout, stderr, stopped = _soft_run(argv, env, timeout, wait_setting(HERDR_GRACE_ENV, env))
    except OSError as e:
        return 127, _result(None, f"cannot run {agent}: {e}")
    if stopped:
        return 124, _result(None, f"herdr-agent switch-profile timed out after {timeout:g}s (stopped with {stopped})")
    try:
        data = json.loads(stdout)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        err = (stderr or stdout or "").strip()[-500:] or "no JSON output"
        return (code if code >= 2 else 65), _result(None, err)
    if code >= 2:
        reported = data.get("error") if isinstance(data.get("error"), str) else ""
        return code, _result(data, (stderr or "").strip()[-500:] or reported.strip()[-500:] or f"exit code {code}")
    return code, _result(data)


def herdr_busy(code: int, data: dict) -> bool:
    return code in (HERDR_REFUSED_HOLD, HERDR_REFUSED_LEGACY) and not data.get("untrusted")


def supports_hold(agent: str, env=None) -> bool:
    try:
        r = subprocess.run([agent, "switch-profile", "--help"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=dict(os.environ if env is None else env), timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return HOLD_FLAG in f"{r.stdout}\n{r.stderr}"


def release_tree(agent: str, root_sid: str, env=None) -> tuple[int, str]:
    try:
        r = subprocess.run([agent, "switch-profile", "--root", root_sid, "--release"], capture_output=True,
                           text=True, stdin=subprocess.DEVNULL, env=dict(os.environ if env is None else env),
                           timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)
    return r.returncode, (r.stderr or r.stdout or "").strip()[-300:]


def _herdr(herdr: str, args: list[str], env=None, timeout: float = 15) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run([herdr, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              env=dict(os.environ if env is None else env), timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def pane_status(herdr: str, pane_id: str, env=None) -> str | None:
    if not herdr or not pane_id:
        return None
    r = _herdr(herdr, ["pane", "get", pane_id], env)
    if r is None or r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return None
    result = data.get("result") if isinstance(data, dict) else None
    pane = result.get("pane") if isinstance(result, dict) else None
    status = pane.get("agent_status") if isinstance(pane, dict) else None
    return status if isinstance(status, str) and status else None


def notify(herdr: str, title: str, body: str, env=None) -> bool:
    r = _herdr(herdr, ["notification", "show", title, "--body", body, "--sound", "request"], env)
    return r is not None and r.returncode == 0


def _ids(items) -> list[str]:
    out = []
    for item in items or []:
        if isinstance(item, dict) and item.get("id") is not None:
            out.append(str(item["id"]))
        elif isinstance(item, (str, int)):
            out.append(str(item))
    return out


def choose_prompt(target: str, live: list, fallback_ids: list, dead_ids: list, cont: bool) -> str:
    if live:
        base = PROMPT_SUBAGENTS.format(target=target)
    else:
        base = PROMPT_CONTINUE.format(target=target) if cont else ""
    parts = [base]
    if live and fallback_ids:
        parts.append(PROMPT_FALLBACK.format(ids=", ".join(map(str, fallback_ids))))
    if dead_ids:
        parts.append(PROMPT_DEAD.format(ids=", ".join(map(str, dead_ids))))
    return " ".join(p for p in parts if p)


def failed_ids(failed) -> tuple[list[str], list[str]]:
    fallback, dead = [], []
    for item in failed or []:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        if item.get("dead") is True:
            dead.append(str(item["id"]))
        elif item.get("fallback"):
            fallback.append(str(item["id"]))
    return fallback, dead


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


def auth_warnings(env) -> list[str]:
    return [f"{var} is set; it overrides the profile login, so the account may not change"
            for var in AUTH_ENV_VARS if env.get(var)]


def precheck(target: str, session_id: str, pid_raw: str, cont: bool, env=None, auto: bool = False,
             checked: bool = False) -> dict:
    env = dict(os.environ if env is None else env)
    if not session_id or not SID_RE.match(session_id):
        raise Refusal(f"bad session id {session_id!r}", 3)
    if not pid_raw or not str(pid_raw).isdigit() or int(pid_raw) <= 1:
        raise Refusal(f"bad process id {pid_raw!r}", 3)
    pid = int(pid_raw)
    job = {"session_id": session_id, "target": target, "from": "", "pid": pid, "continue": bool(cont),
           "transport": "", "subagents": 0, "mode": "rotation" if auto else "manual",
           "warnings": auth_warnings(env)}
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
    if env.get("HERDR_ENV") == "1":
        job["root_pane_id"] = env.get("HERDR_PANE_ID") or ""
        job["herdr"] = job.get("herdr") or shutil.which("herdr", path=env.get("PATH")) or ""
    if job["transport"] == "herdr-pane":
        argv = proc_argv(pid)
        if not argv:
            _refuse(job, f"cannot read the arguments of process {pid}")
        job["argv"] = argv
    cwd = proc_cwd(pid) or os.getcwd()
    job["cwd"] = cwd
    claude_json = trust_file(cfg, target)
    if not is_trusted(cwd, claude_json):
        parent = trusted_parent(cwd, claude_json)
        if parent is None:
            _refuse(job, f"{cwd} is not trusted in profile {target}; run {target}-claude there once and accept "
                         f"the trust dialog")
        job["trust_grant"] = {"file": str(claude_json), "parent": str(parent)}
    holder = lock_busy(session_id)
    if holder:
        _refuse(job, f"a switch of session {session_id} is already running (pid {holder})", retryable=True)
    if target != cfg.default:
        pdir, shared = cfg.profile_dir(target), cfg.base_dir / "projects"
        if not same_link(pdir / "projects", shared):
            _refuse(job, f"{pdir / 'projects'} is not a link to the shared {shared}, so the session transcript "
                         f"cannot be resumed there; run claude-profile ensure {target}")
    launch_dir = cfg.launch_dir(target)
    ok, detail = auth.auth_status(launch_dir, env)
    if not ok:
        _refuse(job, f"profile {target} is not logged in ({detail}); run {target}-claude once and log in")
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
        busy = herdr_busy(code, data)
        if (code != 0 or data.get("error")) and not (busy and checked):
            _refuse(job, f"herdr-agent switch-profile --check failed (exit {code}): "
                         f"{data.get('error') or 'see herdr-agent'}", retryable=busy)
        job["subagents"] = 0 if busy else len(data["switched"])
    return job


def _refuse(job: dict, msg: str, code: int = 3, retryable: bool = False):
    raise Refusal(msg, code, job, retryable)


def start_worker(job: dict, env=None) -> int:
    env = dict(os.environ if env is None else env)
    sid = job["session_id"]
    if not acquire_lock(sid, os.getpid()):
        _refuse(job, f"a switch of session {sid} is already running", retryable=True)
    try:
        log(sid, f"switch requested: {job['from']} -> {job['target']} (pid {job['pid']}, {job['transport']}, "
                 f"{job['subagents']} sub-agents)")
        grant = job.get("trust_grant")
        if grant:
            if not grant_trust(grant["file"], job["cwd"]):
                release_lock(sid, os.getpid())
                _refuse(job, f"cannot record trust for {job['cwd']} in {grant['file']}; run {job['target']}-claude "
                             f"there once and accept the trust dialog")
            log(sid, f"auto-trusted {job['cwd']} (parent {grant['parent']} is trusted)")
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


def cmd_switch(target: str, session_id: str, pid_raw: str, cont: bool, as_json: bool, env=None,
               auto: bool = False, check: bool = False, checked: bool = False) -> int:
    out = {"ok": False, "target": target or "", "from": "", "transport": "", "subagents": 0}
    try:
        job = precheck(target, session_id, pid_raw, cont, env, auto, checked)
        if not check:
            previous = rotation.note_switch(session_id, target)
            try:
                start_worker(job, env)
            except Refusal:
                rotation.revert_switch(session_id, previous)
                raise
    except Refusal as e:
        job = e.job or {}
        out.update({"from": job.get("from", ""), "transport": job.get("transport", ""), "error": str(e),
                    "retryable": e.retryable})
        if job.get("warnings"):
            out["warnings"] = job["warnings"]
        if as_json:
            print(json.dumps(out), flush=True)
        else:
            print(f"claude-profile: {e}", file=sys.stderr)
            for w in job.get("warnings") or []:
                print(f"claude-profile: warning: {w}", file=sys.stderr)
        return e.code
    out.update({"ok": True, "from": job["from"], "transport": job["transport"], "subagents": job["subagents"]})
    if job.get("warnings"):
        out["warnings"] = job["warnings"]
    if as_json:
        print(json.dumps(out), flush=True)
    else:
        action = "can switch" if check else "switching"
        print(f"{action} session {session_id} from {job['from']} to {target} ({job['transport']}, "
              f"{job['subagents']} sub-agents)", flush=True)
        for w in job.get("warnings") or []:
            print(f"claude-profile: warning: {w}", file=sys.stderr)
    return 0


class Worker:
    def __init__(self, job: dict, env=None):
        self.job = job
        self.env = dict(os.environ if env is None else env)
        self.env.pop(JOB_ENV, None)
        self.sid = job["session_id"]
        self.pid = int(job["pid"])
        self.term_wait = wait_setting(TERM_WAIT_ENV, self.env)
        self.agent = job.get("herdr_agent") or ""
        self.held = False

    def log(self, msg: str) -> None:
        log(self.sid, msg)

    @property
    def working_timeout(self) -> float:
        name = WORKING_ROTATION_ENV if self.job.get("mode") == "rotation" else WORKING_MANUAL_ENV
        return wait_setting(name, self.env)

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
            try:
                rc = self.switch()
            except Exception:
                self.log("worker failed:\n" + traceback.format_exc().rstrip())
                rc = 1
            if rc != 0:
                self.notify_failure(rc)
            return rc
        finally:
            self.release_tree()
            release_lock(self.sid, os.getpid())
            self.log("lock released")

    def release_tree(self) -> None:
        if not self.held:
            return
        try:
            code, msg = release_tree(self.agent, self.sid, self.env)
        except Exception as e:
            code, msg = 1, str(e)
        if code == 0:
            self.log(f"herdr-agent tree marker of {self.sid} released")
        else:
            self.log(f"error: herdr-agent switch-profile --release exited {code}: {msg}")

    def notify_failure(self, rc: int) -> None:
        job = self.job
        if self.env.get("HERDR_ENV") != "1":
            return
        herdr = job.get("herdr") or shutil.which("herdr", path=self.env.get("PATH")) or ""
        body = (f"Session {self.sid}: switch {job.get('from')} -> {job.get('target')} failed (exit {rc}); "
                f"see {log_path(self.sid)}")
        try:
            shown = bool(herdr) and notify(herdr, "Profile switch failed", body, self.env)
        except Exception:
            shown = False
        self.log(f"notified: {body}" if shown else f"error: cannot show the herdr notification: {body}")

    def herdr_switch(self, extra: dict) -> tuple[int, dict, bool]:
        job = self.job
        limit = wait_setting(HERDR_BUSY_ENV, self.env)
        end = time.monotonic() + limit
        waited = False
        while True:
            code, data = run_herdr_switch(self.sid, job["config_dir"], job["target"], False, self.env, self.agent,
                                          **extra)
            left = end - time.monotonic()
            if not herdr_busy(code, data) or left <= 0:
                return code, data, False
            if not waited:
                self.log(f"herdr-agent is busy with another switch; waiting up to {limit:g}s")
                waited = True
            time.sleep(min(HERDR_BUSY_POLL, left))
            if not pid_alive(self.pid):
                return code, data, True

    def switch(self) -> int:
        job = self.job
        target = job["target"]
        copied = sessions.copy_session_data(self.sid, job["from_dir"], job["target_dir"])
        self.log(f"copied {len(copied)} per-session files from {job['from_dir']} to {job['target_dir']}")
        sessions.record(self.sid, target)
        self.log(f"session {self.sid} recorded as {target}")
        extra = {}
        refused_code = HERDR_REFUSED_LEGACY
        if self.agent:
            if supports_hold(self.agent, self.env):
                extra = {"hold_pid": os.getpid(), "working_timeout": self.working_timeout}
                self.held = True
                refused_code = HERDR_REFUSED_HOLD
            else:
                self.log(f"{self.agent} does not support {HOLD_FLAG}; calling it without {HOLD_FLAG}, "
                         f"--working-timeout and --release")
        code, data, root_gone = self.herdr_switch(extra)
        if root_gone:
            self.held = False
            self.log(f"process {self.pid} is gone while herdr-agent was busy; the session stays on {job['from']} "
                     f"and is not relaunched")
            sessions.record(self.sid, job["from"])
            return 2
        switched, failed = _ids(data["switched"]), _ids(data["failed"])
        live = _ids(data["live"])
        fallback, dead = failed_ids(data["failed"])
        if code == refused_code:
            self.held = False
            self.log(f"herdr-agent switch-profile refused (exit {code}): {data.get('error', '')}; "
                     f"the root session is left on {job['from']}")
            sessions.record(self.sid, job["from"])
            return 2
        if code not in (0, 1) or data.get("error"):
            self.log(f"herdr-agent switch-profile failed (exit {code}): {data.get('error', '')}; "
                     f"the root session is left on {job['from']}")
            sessions.record(self.sid, job["from"])
            return 2
        self.log(f"sub-agents: {len(switched)} switched {switched}, {len(failed)} failed {data['failed']}, "
                 f"{len(data['skipped'])} skipped; live {live}, on the previous profile {fallback}, dead {dead}")
        prompt = choose_prompt(target, live, fallback, dead, bool(job.get("continue")))
        if job["transport"] == "supervisor":
            rc = self.via_supervisor(switched, failed, prompt)
        else:
            rc = self.via_herdr_pane(prompt)
        if rc == 5:
            self.log(f"the root session was relaunched on {job['from']}, not on {target}")
        elif rc != 0:
            sessions.record(self.sid, job["from"])
            self.log(f"root relaunch did not happen (exit {rc}); session {self.sid} re-recorded as {job['from']}")
        return rc

    def wait_root_turn(self) -> None:
        pane, herdr = self.job.get("root_pane_id") or "", self.job.get("herdr") or ""
        if not pane or not herdr:
            self.log("the root pane is unknown (no HERDR_PANE_ID or herdr); not waiting for the root turn")
            return
        limit = self.working_timeout
        end = time.monotonic() + limit
        waited = False
        while True:
            status = pane_status(herdr, pane, self.env)
            if status is None:
                self.log(f"cannot read the status of root pane {pane}; not waiting for the root turn")
                return
            if status != "working":
                if waited:
                    self.log(f"root pane {pane} is {status}; the root turn ended")
                return
            if not waited:
                self.log(f"root pane {pane} is working; waiting up to {limit:g}s for the turn to end")
                waited = True
            if time.monotonic() >= end:
                self.log(f"root pane {pane} is still working after {limit:g}s; switching anyway")
                return
            time.sleep(PANE_POLL)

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

    def still_supervised(self) -> bool:
        if self.supervised():
            return True
        if not pid_alive(self.pid):
            self.log(f"process {self.pid} is gone; the root session is not relaunched")
        return False

    def via_supervisor(self, switched: list[str], failed: list[str], prompt: str) -> int:
        if not self.still_supervised():
            return 3
        self.wait_root_turn()
        if not self.still_supervised():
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

    def pane_run(self, cmd: str) -> bool:
        job = self.job
        self.log(f"herdr pane run {job['pane_id']} {cmd}")
        try:
            r = subprocess.run([job["herdr"], "pane", "run", job["pane_id"], cmd], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, env=self.env, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            self.log(f"error: herdr pane run failed: {e}")
            return False
        if r.returncode != 0:
            self.log(f"error: herdr pane run exited {r.returncode}: {(r.stderr or r.stdout).strip()[-500:]}")
            return False
        return True

    def via_herdr_pane(self, prompt: str) -> int:
        job = self.job
        argv = job.get("argv") or []

        def same_process() -> bool:
            if proc_argv(self.pid) != argv:
                self.log(f"process {self.pid} is no longer the root claude; not sending SIGTERM")
                return False
            return True

        if not argv:
            return 3
        if pid_alive(self.pid) and proc_argv(self.pid) == argv:
            self.wait_root_turn()
        if not self.terminate(same_process):
            return 3
        args, cwd = claude_args(argv), job.get("cwd", "")
        if self.pane_run(pane_command(job["target"], self.sid, args, prompt, cwd)):
            return 0
        origin = job["from"]
        self.log(f"relaunch on {job['target']} failed; relaunching the root session on {origin}")
        if self.pane_run(pane_command(origin, self.sid, args, prompt, cwd)):
            sessions.record(self.sid, origin)
            rotation.note_switch(self.sid, origin)
            self.log(f"session {self.sid} re-recorded as {origin}")
            return 5
        self.log(f"error: the root session was relaunched on neither {job['target']} nor {origin}; "
                 f"resume it by hand with {origin}-claude --resume {self.sid}")
        return 4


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
