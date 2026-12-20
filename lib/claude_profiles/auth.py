from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess

CLAUDE_BIN_ENV = "CLAUDE_PROFILES_CLAUDE_BIN"
TIMEOUT = 15.0
EXPIRY_MARGIN = dt.timedelta(minutes=5)


def claude_bin(env=None) -> str | None:
    env = os.environ if env is None else env
    raw = env.get(CLAUDE_BIN_ENV)
    if raw:
        return os.path.expanduser(raw)
    return shutil.which("claude", path=env.get("PATH"))


def _expiry(raw) -> dt.datetime | None:
    if isinstance(raw, bool):
        raise ValueError(raw)
    if isinstance(raw, (int, float)):
        secs = raw / 1000 if raw > 1e11 else raw
        return dt.datetime.fromtimestamp(secs, dt.timezone.utc)
    if not isinstance(raw, str):
        raise ValueError(raw)
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    when = dt.datetime.fromisoformat(text)
    return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


def auth_status(launch_dir, env=None, now: dt.datetime | None = None) -> tuple[bool, str]:
    env = dict(os.environ if env is None else env)
    binary = claude_bin(env)
    if not binary:
        return False, "claude not found in PATH"
    if launch_dir:
        env["CLAUDE_CONFIG_DIR"] = str(launch_dir)
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    try:
        r = subprocess.run([binary, "auth", "status", "--json"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=env, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"claude auth status timed out after {TIMEOUT:g}s"
    except OSError as e:
        return False, f"cannot run {binary}: {e}"
    try:
        data = json.loads(r.stdout)
    except ValueError:
        data = None
    if r.returncode != 0:
        if isinstance(data, dict) and data.get("loggedIn") is False:
            return False, "loggedIn is false"
        tail = (r.stderr or r.stdout or "").strip()[-200:]
        return False, f"claude auth status exited {r.returncode}" + (f": {tail}" if tail else "")
    if not isinstance(data, dict):
        return False, "claude auth status printed no JSON object"
    if data.get("loggedIn") is not True:
        return False, f"loggedIn is {json.dumps(data.get('loggedIn'))}"
    raw = data.get("loginExpiresAt")
    if raw in (None, ""):
        return True, "logged in"
    try:
        when = _expiry(raw)
    except (ValueError, TypeError, OverflowError, OSError):
        return False, f"cannot read loginExpiresAt {raw!r}"
    now = now or dt.datetime.now(dt.timezone.utc)
    if when <= now + EXPIRY_MARGIN:
        return False, f"the login expires at {when.isoformat(timespec='seconds')}"
    return True, f"logged in until {when.isoformat(timespec='seconds')}"
