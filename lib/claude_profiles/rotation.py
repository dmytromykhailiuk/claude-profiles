from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

from .config import Config, real, state_dir
from .util import read_json, write_json

WINDOW_KINDS = ("five_hour", "seven_day")
CLEAR_GRACE = dt.timedelta(seconds=60)
STALE_SWITCH = dt.timedelta(minutes=15)


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime | None) -> str | None:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds") if t is not None else None


def parse_iso(raw) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        t = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return t.replace(tzinfo=dt.timezone.utc) if t.tzinfo is None else t


def rotation_dir() -> Path:
    return state_dir() / "rotation"


def usage_dir() -> Path:
    return state_dir() / "usage"


def binding_path(session_id: str) -> Path:
    return rotation_dir() / f"{session_id}.json"


def usage_path(profile: str) -> Path:
    return usage_dir() / f"{profile}.json"


def _read(path: Path) -> dict | None:
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def new_binding(session_id: str, profiles: list[str], now: dt.datetime | None = None) -> dict:
    return {"version": 1, "session_id": session_id, "profiles": list(profiles), "created_at": iso(now or now_utc()),
            "last_switch_at": None, "last_target": None, "resume_at": None, "wait_target": None}


def load_binding(session_id: str) -> dict | None:
    data = _read(binding_path(session_id))
    if data is None or not isinstance(data.get("profiles"), list):
        return None
    data["profiles"] = [p for p in data["profiles"] if isinstance(p, str)]
    for key in ("created_at", "last_switch_at", "last_target", "resume_at", "wait_target"):
        data.setdefault(key, None)
    data["session_id"] = session_id
    return data


def save_binding(binding: dict) -> None:
    write_json(binding_path(binding["session_id"]), binding)


def delete_binding(session_id: str) -> bool:
    try:
        binding_path(session_id).unlink()
    except FileNotFoundError:
        return False
    return True


def list_bindings() -> list[dict]:
    try:
        names = sorted(p.name for p in rotation_dir().iterdir() if p.suffix == ".json" and not p.name.startswith("."))
    except OSError:
        return []
    out = []
    for name in names:
        b = load_binding(name[:-len(".json")])
        if b is not None:
            out.append(b)
    return out


SWITCH_FIELDS = ("last_switch_at", "last_target", "resume_at", "wait_target")


def note_switch(session_id: str, target: str, now: dt.datetime | None = None) -> dict | None:
    binding = load_binding(session_id)
    if binding is None:
        return None
    before = {k: binding.get(k) for k in SWITCH_FIELDS}
    binding.update(last_switch_at=iso(now or now_utc()), last_target=target, resume_at=None, wait_target=None)
    wrote = {k: binding.get(k) for k in SWITCH_FIELDS}
    try:
        save_binding(binding)
    except OSError:
        return None
    return {"session_id": session_id, "before": before, "wrote": wrote}


def revert_switch(session_id: str, previous: dict | None) -> None:
    if previous is None or previous.get("session_id") != session_id:
        return
    binding = load_binding(session_id)
    if binding is None or any(binding.get(k) != v for k, v in previous["wrote"].items()):
        return
    binding.update(previous["before"])
    try:
        save_binding(binding)
    except OSError:
        pass


def set_wait(binding: dict, target: str, resume_at: dt.datetime) -> dict:
    binding.update(resume_at=iso(resume_at), wait_target=target)
    save_binding(binding)
    return binding


def clear_wait(binding: dict) -> dict:
    binding.update(resume_at=None, wait_target=None)
    save_binding(binding)
    return binding


def profile_of_env(cfg: Config, env=None) -> str | None:
    env = os.environ if env is None else env
    cur = cfg.current(env)
    name = cur["name"]
    if not cfg.known(name) or real(cfg.profile_dir(name)) != real(cur["config_dir"]):
        return None
    return name


def parse_window(spec: str) -> tuple[str, float, str | None]:
    kind, sep, rest = (spec or "").partition("=")
    kind = kind.strip()
    if not sep or kind not in WINDOW_KINDS:
        raise ValueError(f"bad --window {spec!r}: use KIND=PCT[@ISO] with KIND one of {', '.join(WINDOW_KINDS)}")
    pct_raw, at, when = rest.partition("@")
    try:
        pct = float(pct_raw)
    except ValueError:
        raise ValueError(f"bad --window {spec!r}: {pct_raw!r} is not a number") from None
    if pct != pct or pct < 0:
        raise ValueError(f"bad --window {spec!r}: the percentage must be >= 0")
    resets = None
    if at and when.strip():
        t = parse_iso(when)
        if t is None:
            raise ValueError(f"bad --window {spec!r}: {when!r} is not an ISO time")
        resets = iso(t)
    return kind, pct, resets


def load_snapshot(profile: str) -> dict | None:
    data = _read(usage_path(profile))
    if data is None:
        return None
    if not isinstance(data.get("windows"), dict):
        data["windows"] = {}
    return data


def report(profile: str, session_id: str, agent_id: str | None, windows: dict, exhausted: bool, cfg: dict,
           now: dt.datetime | None = None) -> dict:
    now = now or now_utc()
    prev = load_snapshot(profile) or {}
    merged = {k: v for k, v in (prev.get("windows") or {}).items() if k in WINDOW_KINDS and isinstance(v, dict)}
    for kind, (pct, resets) in windows.items():
        merged[kind] = {"percent_used": float(pct), "resets_at": resets}
    exhausted_at = prev.get("exhausted_at") if isinstance(prev.get("exhausted_at"), str) else None
    if exhausted:
        exhausted_at = iso(now)
    else:
        since = parse_iso(exhausted_at)
        below = all(_pct(w) < cfg["threshold_pct"] for w in merged.values())
        if since is None or (below and now > since + CLEAR_GRACE):
            exhausted_at = None
    snap = {"version": 1, "profile": profile, "updated_at": iso(now), "windows": merged,
            "exhausted_at": exhausted_at, "reported_by": {"session_id": session_id, "agent_id": agent_id or None}}
    write_json(usage_path(profile), snap)
    return snap


def _pct(window) -> float:
    try:
        return float(window.get("percent_used"))
    except (AttributeError, TypeError, ValueError):
        return 0.0


def available_at(snapshot: dict | None, now: dt.datetime, cfg: dict) -> dt.datetime | None:
    if not isinstance(snapshot, dict):
        return None
    blocks = []
    for kind in WINDOW_KINDS:
        window = (snapshot.get("windows") or {}).get(kind)
        if not isinstance(window, dict) or _pct(window) < cfg["threshold_pct"]:
            continue
        resets = parse_iso(window.get("resets_at"))
        if resets is not None and resets > now:
            blocks.append(resets)
    exhausted = parse_iso(snapshot.get("exhausted_at"))
    if exhausted is not None and not blocks:
        until = exhausted + dt.timedelta(seconds=cfg["error_cooldown_seconds"])
        if until > now:
            blocks.append(until)
    return max(blocks) if blocks else None


def is_blocked(snapshot: dict | None, now: dt.datetime, cfg: dict) -> bool:
    return available_at(snapshot, now, cfg) is not None


def _ring(profiles: list[str], current: str | None) -> list[str]:
    if current in profiles:
        i = profiles.index(current)
        return profiles[i + 1:] + profiles[:i]
    return list(profiles)


def _result(action: str, reason: str, current, candidates=(), target=None, resume_at=None) -> dict:
    return {"ok": True, "action": action, "reason": reason, "current": current, "candidates": list(candidates),
            "target": target, "resume_at": resume_at}


def decide(binding: dict | None, current: str | None, snapshots: dict, switching: bool, now: dt.datetime,
           cfg: dict) -> dict:
    if binding is None:
        return _result("none", "unbound", current)
    if switching:
        return _result("none", "switching", current)
    profiles = list(dict.fromkeys(p for p in binding.get("profiles") or [] if isinstance(p, str)))
    ring = _ring(profiles, current)

    def free(name: str) -> bool:
        return not is_blocked(snapshots.get(name), now, cfg)

    resume_at = parse_iso(binding.get("resume_at"))
    if resume_at is not None:
        wait_target = binding.get("wait_target") or current
        if now < resume_at:
            return _result("none", "waiting", current, target=wait_target, resume_at=iso(resume_at))
        if wait_target and (wait_target == current or wait_target in profiles) and free(wait_target):
            if wait_target != current:
                rest = [p for p in ring if p != wait_target and free(p)]
                return _result("switch", "wait_over", current, [wait_target, *rest], wait_target)
            return _result("resume", "wait_over", current, target=current)
    if not current or free(current):
        return _result("none", "ok", current)
    candidates = [p for p in ring if p != current and free(p)]
    if candidates:
        return _result("switch", "blocked", current, candidates, candidates[0])
    pool = list(dict.fromkeys([current, *profiles])) if current else profiles
    best, best_at = None, None
    for name in pool:
        at = available_at(snapshots.get(name), now, cfg) or now
        if best_at is None or at < best_at:
            best, best_at = name, at
    if best is None:
        return _result("none", "ok", current)
    margin = dt.timedelta(seconds=cfg["resume_margin_seconds"])
    return _result("wait", "all_blocked", current, target=best, resume_at=iso(best_at + margin))


def stale_switch_warning(binding: dict, current: str | None, log_file: Path, now: dt.datetime) -> str | None:
    last = parse_iso(binding.get("last_switch_at"))
    target = binding.get("last_target")
    if last is None or not target or current == target or now - last <= STALE_SWITCH:
        return None
    return f"the switch to {target} did not happen, see {log_file}"
