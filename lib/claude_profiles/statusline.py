from __future__ import annotations

import datetime as dt
import json
import math
import os
import shutil
import sys
import tempfile

from . import rotation
from .config import COLOR_CODES, PACKAGE_ROOT, Config, install_root


SAME_RESET_SECONDS = 300


def tag(cfg: Config, env=None) -> str:
    cur = cfg.current(env)
    r, g, b = COLOR_CODES.get(cur["color"], COLOR_CODES["magenta"])
    return f"\x1b[1m\x1b[38;2;{r};{g};{b}m[{cur['name']}]\x1b[0m"


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    return out if math.isfinite(out) else None


def _fresh_window(own, snap, now: float):
    own_window = own if isinstance(own, dict) else {}
    snap_window = snap if isinstance(snap, dict) else {}
    own_pct, own_reset = _number(own_window.get("used_percentage")), _number(own_window.get("resets_at"))
    snap_pct, snap_time = _number(snap_window.get("percent_used")), rotation.parse_iso(snap_window.get("resets_at"))
    has_own = own_pct is not None
    has_snap = snap_pct is not None and snap_time is not None
    if not has_own and not has_snap:
        return own
    snap_reset = snap_time.timestamp() if has_snap else 0.0
    own_live = has_own and (own_reset is None or own_reset > now)
    snap_live = has_snap and snap_reset > now
    if not own_live and not snap_live:
        return {"used_percentage": 0}
    if own_live and snap_live:
        same_window = own_reset is None or abs(snap_reset - own_reset) <= SAME_RESET_SECONDS
        own_live = own_pct >= snap_pct if same_window else own_reset > snap_reset
    if own_live:
        return own
    return {"used_percentage": math.floor(snap_pct), "resets_at": int(snap_reset)}


def fresh_limits(rate_limits: dict | None, snapshot: dict | None, now: dt.datetime) -> dict:
    out = dict(rate_limits) if isinstance(rate_limits, dict) else {}
    windows = snapshot.get("windows") if isinstance(snapshot, dict) else None
    windows = windows if isinstance(windows, dict) else {}
    for kind in rotation.WINDOW_KINDS:
        window = _fresh_window(out.get(kind), windows.get(kind), now.timestamp())
        if window is not None:
            out[kind] = window
    return out


def refresh(raw: str, cfg: Config, env=None) -> str:
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return raw
        profile = rotation.profile_of_env(cfg, env)
        if profile is None:
            return raw
        own = data.get("rate_limits")
        limits = fresh_limits(own, rotation.load_snapshot(profile), rotation.now_utc())
        if limits == (own if isinstance(own, dict) else {}):
            return raw
        data["rate_limits"] = limits
        return json.dumps(data)
    except Exception:
        return raw


def _read_stdin() -> str | None:
    try:
        if sys.stdin.isatty():
            return None
        buffer = getattr(sys.stdin, "buffer", None)
        return sys.stdin.read() if buffer is None else buffer.read().decode("utf-8", "surrogateescape")
    except (OSError, ValueError, AttributeError):
        return None


def _write_stdout(text: str) -> None:
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        sys.stdout.write(text)
        return
    try:
        buffer.write(text.encode("utf-8", "surrogateescape"))
        buffer.flush()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def run_input(cfg: Config | None) -> int:
    raw = _read_stdin() or ""
    _write_stdout(raw if cfg is None else refresh(raw, cfg))
    return 0


def _put_on_stdin(text: str) -> None:
    with tempfile.TemporaryFile() as f:
        f.write(text.encode("utf-8", "surrogateescape"))
        f.seek(0)
        os.dup2(f.fileno(), 0)


def dashboard_script():
    for root in (PACKAGE_ROOT, install_root()):
        script = root / "statusline" / "dashboard.js"
        if script.is_file():
            return script
    return None


def run(cfg: Config, mode: str) -> int:
    if mode == "input":
        return run_input(cfg)
    raw = _read_stdin()
    if mode == "full":
        node, script = shutil.which("node"), dashboard_script()
        if node and script:
            try:
                if raw is not None:
                    _put_on_stdin(refresh(raw, cfg))
                sys.stdout.flush()
                os.execv(node, [node, str(script)])
            except OSError:
                pass
    print(tag(cfg))
    return 0
