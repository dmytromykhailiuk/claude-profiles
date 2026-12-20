from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import links, rotation, sessions
from .config import Config, load, state_dir
from .util import CliError, die, warn, write_json

SUPERVISOR_PID_ENV = "CLAUDE_PROFILES_SUPERVISOR_PID"
DISABLE_DIALOG_ENV = "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"
CLAUDE = "claude"

VALUE_FLAGS = frozenset({
    "--model", "--permission-mode", "--settings", "--agent", "--agents",
    "--append-system-prompt", "--system-prompt", "--name", "-n",
    "--output-format", "--input-format", "--setting-sources",
    "--fallback-model", "--effort", "--max-turns", "--max-budget-usd",
    "--permission-prompt-tool", "--debug-file", "--session-name",
    "--betas", "--teammate-mode", "--worktree", "-w",
})
VARIADIC_FLAGS = frozenset({
    "--add-dir", "--allowedTools", "--allowed-tools", "--disallowedTools",
    "--disallowed-tools", "--mcp-config", "--plugin-dir", "--tools",
})
BOOL_FLAGS = frozenset({
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--verbose", "--debug", "-d", "--chrome", "--no-chrome", "--bare",
    "--strict-mcp-config", "--mcp-debug", "--disable-slash-commands",
    "--include-partial-messages", "--replay-user-messages",
    "--no-session-persistence", "--brief", "--ide", "--help", "-h", "--version", "-v",
})
DROP_VALUE_FLAGS = frozenset({"--session-id", "--resume", "-r", "--from-pr"})
DROP_BOOL_FLAGS = frozenset({"--continue", "-c", "--fork-session", "-p", "--print"})
FORWARDED = (signal.SIGTERM, signal.SIGHUP)
FALLBACK_ENV = "CLAUDE_PROFILES_SWITCH_FALLBACK_S"
FALLBACK_DEFAULT_S = 30.0


def switch_dir() -> Path:
    return state_dir() / "switch"


def done_dir() -> Path:
    return switch_dir() / "done"


def request_path(pid: int) -> Path:
    return switch_dir() / f"{int(pid)}.json"


def done_path(session_id: str, ts: int | None = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id or "unknown")
    return done_dir() / f"{safe}-{int(time.time()) if ts is None else ts}.json"


def _is_flag(token: str) -> bool:
    return token.startswith("-") and token != "-"


def filter_args(argv: list[str]) -> list[str]:
    out: list[str] = []
    i, n = 0, len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--":
            break
        if not _is_flag(tok):
            i += 1
            continue
        if "=" in tok and tok.startswith("--"):
            if tok.split("=", 1)[0] not in DROP_VALUE_FLAGS | DROP_BOOL_FLAGS:
                out.append(tok)
            i += 1
            continue
        if tok in DROP_BOOL_FLAGS:
            i += 1
            continue
        if tok in DROP_VALUE_FLAGS:
            i += 1
            if i < n and not _is_flag(argv[i]):
                i += 1
            continue
        if tok in VARIADIC_FLAGS:
            out.append(tok)
            i += 1
            while i < n and not _is_flag(argv[i]):
                out.append(argv[i])
                i += 1
            continue
        out.append(tok)
        i += 1
        if tok in BOOL_FLAGS:
            continue
        if (tok in VALUE_FLAGS or tok.startswith("--")) and i < n and not _is_flag(argv[i]):
            out.append(argv[i])
            i += 1
    return out


def relaunch_args(argv: list[str], session_id: str, prompt: str = "") -> list[str]:
    return ["--resume", session_id, *filter_args(argv), *([prompt] if prompt else [])]


def child_env(env, config_dir, supervisor_pid: int, switched: bool) -> dict:
    out = dict(env)
    if config_dir:
        out["CLAUDE_CONFIG_DIR"] = str(config_dir)
    else:
        out.pop("CLAUDE_CONFIG_DIR", None)
    out[SUPERVISOR_PID_ENV] = str(supervisor_pid)
    if switched:
        out[DISABLE_DIALOG_ENV] = "1"
    return out


def ensure_profile(cfg: Config, name: str) -> Path | None:
    if name == cfg.default:
        return cfg.launch_dir(name)
    if name not in cfg.others():
        die(f"no profile {name}; create it with `claude-profile add {name}`", 2)
    pdir = cfg.profile_dir(name)
    for p in links.ensure_links(cfg, name, pdir):
        warn(p)
    return pdir


def read_request(path: Path) -> dict | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _valid(req: dict) -> bool:
    return (req.get("version", 1) == 1 and isinstance(req.get("session_id"), str) and bool(req["session_id"])
            and isinstance(req.get("target"), str) and bool(req["target"]))


def archive_request(path: Path, req: dict, aborted: bool = False) -> Path | None:
    dest = done_path(req.get("session_id") if isinstance(req.get("session_id"), str) else f"pid{path.stem}")
    try:
        if aborted:
            write_json(dest, {**req, "aborted": True})
            path.unlink()
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, dest)
    except OSError as e:
        warn(f"cannot move {path} to {dest.parent}: {e}")
        return None
    return dest


def _ids(req: dict, key: str) -> list[str]:
    sub = req.get("subagents")
    vals = sub.get(key) if isinstance(sub, dict) else None
    return [str(v) for v in vals] if isinstance(vals, list) else []


def summary(req: dict) -> str:
    switched, failed = _ids(req, "switched"), _ids(req, "failed")
    line = (f"resuming session {req['session_id']} on profile {req['target']}"
            f" (sub-agents: {len(switched)} switched, {len(failed)} failed")
    return line + (f": {', '.join(failed)})" if failed else ")")


def exit_code(status: int) -> int:
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return os.WEXITSTATUS(status)


def _stopped(pid: int) -> bool:
    ps = shutil.which("ps") or "/bin/ps"
    try:
        out = subprocess.run([ps, "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return out.strip().startswith("T")


def fallback_window(env) -> float:
    try:
        value = float(env.get(FALLBACK_ENV, ""))
    except (TypeError, ValueError):
        return FALLBACK_DEFAULT_S
    return value if value >= 0 else FALLBACK_DEFAULT_S


def fallback_prompt(last: dict) -> str:
    prompt = last["prompt"]
    if not prompt:
        return ""
    from .switch import PROMPT_CONTINUE, PROMPT_SUBAGENTS
    head = (f"Relaunching on the {last['target']} profile failed; the session was resumed on the previous profile"
            f" {last['from']}.")
    relaunched = PROMPT_SUBAGENTS.format(target=last["target"])
    relaunched = relaunched[:relaunched.index(".") + 1]
    switched = PROMPT_CONTINUE.format(target=last["target"])
    if prompt.startswith(relaunched):
        return head + prompt[len(relaunched):]
    if prompt.startswith(switched):
        return f"{head} Continue from where you stopped.{prompt[len(switched):]}"
    return f"{head} {prompt}"


class Supervisor:
    def __init__(self, name: str, args: list[str], env=None):
        self.name = name
        self.args = list(args)
        self.env = dict(os.environ if env is None else env)
        self.child: int | None = None
        self.aborted: int | None = None

    def _forward(self, signum, _frame) -> None:
        if self.aborted is None:
            self.aborted = signum
        if self.child is not None:
            try:
                os.kill(self.child, signum)
            except OSError:
                pass

    def install_signals(self) -> None:
        if signal.getsignal(signal.SIGINT) is not signal.SIG_IGN:
            signal.signal(signal.SIGINT, lambda *_: None)
        for sig in FORWARDED:
            if signal.getsignal(sig) is not signal.SIG_IGN:
                signal.signal(sig, self._forward)

    def wait(self, pid: int) -> int:
        while True:
            _, status = os.waitpid(pid, os.WUNTRACED)
            if not os.WIFSTOPPED(status):
                return status
            if not _stopped(pid):
                continue
            os.kill(os.getpid(), signal.SIGSTOP)
            if _stopped(pid):
                try:
                    os.kill(pid, signal.SIGCONT)
                except OSError:
                    pass

    def spawn(self, args: list[str], env: dict) -> tuple[int, int]:
        try:
            proc = subprocess.Popen([CLAUDE, *args], env=env)
        except OSError as e:
            die(f"cannot run {CLAUDE}: {e}", 127)
        self.child = proc.pid
        stale = request_path(proc.pid)
        req = read_request(stale)
        if req is not None:
            archive_request(stale, req, aborted=True)
        try:
            status = self.wait(proc.pid)
        finally:
            self.child = None
        proc.returncode = exit_code(status)
        return proc.pid, status

    def fallback(self, last: dict, code: int, elapsed: float) -> tuple[bool, Path | None]:
        sid, frm, target = last["session_id"], last["from"], last["target"]
        try:
            config_dir = ensure_profile(load(), frm)
        except CliError as e:
            warn(f"cannot fall back to profile {frm}: {e}")
            return False, None
        msg = (f"claude exited with code {code} {elapsed:.1f}s after the switch to {target};"
               f" resuming session {sid} on the previous profile {frm}")
        print(f"claude-profile: {msg}", file=sys.stderr, flush=True)
        rotation.note_switch(sid, frm)
        try:
            sessions.record(sid, frm)
            from .switch import log
            log(sid, f"supervisor fallback: {msg}")
        except OSError as e:
            warn(f"cannot record the fallback of {sid}: {e}")
        return True, config_dir

    def run(self) -> int:
        self.install_signals()
        cfg = load()
        config_dir = ensure_profile(cfg, self.name)
        args, switched = self.args, False
        window = fallback_window(self.env)
        last: dict | None = None
        while True:
            if self.aborted is not None:
                return 128 + self.aborted
            started = time.monotonic()
            pid, status = self.spawn(args, child_env(self.env, config_dir, os.getpid(), switched))
            elapsed = time.monotonic() - started
            code = exit_code(status)
            path = request_path(pid)
            req = read_request(path)
            if req is None:
                if last is None or code == 0 or self.aborted is not None or elapsed >= window:
                    return code
                ok, config_dir = self.fallback(last, code, elapsed)
                if not ok:
                    return code
                args, last = relaunch_args(self.args, last["session_id"], fallback_prompt(last)), None
                continue
            if self.aborted is not None or not _valid(req):
                if self.aborted is None:
                    warn(f"ignoring invalid switch request {path}")
                archive_request(path, req, aborted=True)
                return code
            print(f"claude-profile: {summary(req)}", file=sys.stderr, flush=True)
            archive_request(path, req)
            try:
                config_dir = ensure_profile(load(), req["target"])
            except CliError as e:
                warn(f"{e}; using the config dir from the switch request")
                config_dir = req.get("config_dir") or None
            prompt = req.get("prompt") if isinstance(req.get("prompt"), str) else ""
            frm = req.get("from") if isinstance(req.get("from"), str) else ""
            last = ({"session_id": req["session_id"], "target": req["target"], "from": frm, "prompt": prompt}
                    if frm and frm != req["target"] else None)
            args, switched = relaunch_args(self.args, req["session_id"], prompt), True
