from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from . import links, sessions
from .config import Config, config_path, default_base_dir, load
from .util import atomic_write, read_json

LEGACY_DEFAULT = "personal"
LEGACY_SHARE_CANDIDATES = ("shared", "profiles", "statusline", "statusline.js", "vault")


def legacy_registry(base: Path) -> Path:
    return base / "shared" / "claude-profiles.json"


def legacy_map(base: Path) -> Path:
    return base / "shared" / "session-accounts.jsonl"


def _read_registry(path: Path) -> dict:
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return {}
    profiles = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(profiles, dict):
        return {}
    return {n: e for n, e in profiles.items()
            if isinstance(n, str) and isinstance(e, dict) and isinstance(e.get("config_dir"), str) and e["config_dir"]}


def _plan_config(cfg: Config, legacy: dict) -> dict:
    before = copy.deepcopy(cfg.data)
    if not cfg.initialized:
        placeholder = cfg.profiles.pop(cfg.default, None)
        cfg.data["default_profile"] = LEGACY_DEFAULT
        cfg.data["base_dir"] = str(cfg.base_dir if cfg.exists else default_base_dir())
        if isinstance(placeholder, dict):
            cfg.profiles.setdefault(LEGACY_DEFAULT, placeholder)
        cfg.profiles.setdefault(cfg.default, {"color": "green"})["config_dir"] = cfg.data["base_dir"]
    added = []
    for name, entry in sorted(legacy.items()):
        if name == cfg.default or name in cfg.profiles:
            continue
        new = {"config_dir": entry["config_dir"]}
        if entry.get("color"):
            new["color"] = entry["color"]
        cfg.profiles[name] = new
        added.append(name)
    shared = cfg.data["shared"]
    skip = set(links.DEFAULT_SHARED) | set(shared["extra"]) | set(shared["exclude"])
    extra = []
    for item in LEGACY_SHARE_CANDIDATES:
        if item in skip:
            continue
        if any(os.path.islink(Path(e["config_dir"]).expanduser() / item) for e in legacy.values()):
            shared["extra"].append(item)
            extra.append(item)
    changed = not cfg.exists or cfg.data != before
    return {"path": str(config_path()), "changed": changed, "profiles_added": added, "extra_added": extra}


def _plan_sessions(base: Path) -> tuple[dict, str]:
    src, dst = legacy_map(base), sessions.map_path()
    present = set()
    existing = ""
    try:
        existing = dst.read_text(encoding="utf-8")
        present = {line.strip() for line in existing.splitlines() if line.strip()}
    except OSError:
        pass
    fresh = []
    try:
        with open(src, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line in present:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("session_id"):
                    present.add(line)
                    fresh.append(line)
    except OSError:
        pass
    text = ""
    if fresh:
        text = existing + ("" if not existing or existing.endswith("\n") else "\n") + "\n".join(fresh) + "\n"
    return {"path": str(dst), "source": str(src), "added": len(fresh)}, text


def migrate(dry_run: bool = False) -> dict:
    cfg = load()
    base = cfg.base_dir if cfg.initialized else default_base_dir()
    registry = legacy_registry(base)
    legacy = _read_registry(registry)
    config_report = _plan_config(cfg, legacy) if legacy else {
        "path": str(config_path()), "changed": False, "profiles_added": [], "extra_added": []}
    sessions_report, sessions_text = _plan_sessions(base)
    if not dry_run:
        if config_report["changed"]:
            cfg.save()
        if sessions_text:
            atomic_write(sessions.map_path(), sessions_text)
    return {"dry_run": dry_run, "registry": str(registry), "config": config_report, "sessions": sessions_report}


def render(report: dict) -> str:
    prefix = "would " if report["dry_run"] else ""
    cfg, ses = report["config"], report["sessions"]
    lines = []
    if cfg["changed"]:
        lines.append(f"{prefix}write {cfg['path']}")
        for name in cfg["profiles_added"]:
            lines.append(f"  profile {name}")
        for item in cfg["extra_added"]:
            lines.append(f"  shared extra {item}")
    if ses["added"]:
        lines.append(f"{prefix}append {ses['added']} session(s) to {ses['path']}")
    if not lines:
        lines.append("nothing to migrate")
    return "\n".join(lines)
