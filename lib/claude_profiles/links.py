from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .config import Config, home, state_dir
from .util import atomic_write, die, same_link, stamp, warn

DEFAULT_SHARED = ("CLAUDE.md", "settings.json", "keybindings.json", "skills", "agents", "commands", "output-styles",
                  "hooks", "plugins", "projects", "plans")
NEVER_SHARED = frozenset({
    ".claude.json", ".credentials.json", "history.jsonl", "sessions", "session-env", "shell-snapshots", "todos",
    "statsig", "ide", "cache", "debug", "file-history", "paste-cache", "telemetry", "backups", "stats-cache.json",
    "settings.local.json",
})
SEED_KEYS = ("hasCompletedOnboarding", "lastOnboardingVersion", "installMethod", "autoUpdates",
             "autoUpdatesProtectedForNative", "hasIdeOnboardingBeenShown", "lastReleaseNotesSeen")


def backups_dir() -> Path:
    return state_dir() / "backups"


def valid_item(item: str) -> bool:
    return bool(item) and "/" not in item and "\\" not in item and item not in (".", "..") \
        and item not in NEVER_SHARED and not item.endswith(".lock")


def check_item(item: str) -> None:
    if item in NEVER_SHARED:
        die(f"{item} is per-account data and is never shared")
    if not valid_item(item):
        die(f"bad item {item!r}: use a single file or directory name inside the base dir")


def shared_items(cfg: Config) -> list[str]:
    shared = cfg.data["shared"]
    exclude = {x for x in shared.get("exclude") or [] if isinstance(x, str)}
    items = [i for i in DEFAULT_SHARED if i not in exclude]
    for extra in shared.get("extra") or []:
        if isinstance(extra, str) and extra not in items and extra not in exclude:
            items.append(extra)
    return [i for i in items if valid_item(i)]


def _merge_diverged_file(cfg: Config, name: str, item: str, src: Path, dst: Path) -> None:
    bdir = backups_dir()
    if src.exists() and src.read_bytes() == dst.read_bytes():
        dst.unlink()
        dst.symlink_to(src)
        return
    bdir.mkdir(parents=True, exist_ok=True)
    if not src.exists() or dst.stat().st_mtime > src.stat().st_mtime:
        if src.exists():
            shutil.copy2(src, bdir / f"{item}.{cfg.default}-{stamp()}")
        target = Path(os.path.realpath(src)) if src.is_symlink() else src
        atomic_write(target, dst.read_bytes(), dst.stat().st_mode & 0o777)
        dst.unlink()
        warn(f"{name}: {dst} had replaced its symlink; its newer content is now shared in {src} "
             f"(previous shared copy in {bdir})")
    else:
        kept = bdir / f"{item}.{name}-{stamp()}"
        shutil.move(str(dst), kept)
        warn(f"{name}: {dst} had replaced its symlink with an older copy; kept it as {kept}")
    dst.symlink_to(src)


def ensure_links(cfg: Config, name: str, pdir: Path) -> list[str]:
    problems = []
    pdir.mkdir(parents=True, exist_ok=True)
    for item in shared_items(cfg):
        src, dst = cfg.base_dir / item, pdir / item
        if not os.path.lexists(src) or same_link(dst, src):
            continue
        if dst.is_symlink():
            dst.unlink()
            dst.symlink_to(src)
        elif not os.path.lexists(dst):
            dst.symlink_to(src)
        elif dst.is_file() and src.is_file():
            _merge_diverged_file(cfg, name, item, src, dst)
        else:
            problems.append(f"{dst} is a real {'directory' if dst.is_dir() else 'file'}, not a link to {src}; "
                            f"move its content into {src} and delete it")
    return problems


def unshare(cfg: Config, item: str, pdir: Path) -> bool:
    src, dst = cfg.base_dir / item, pdir / item
    if not same_link(dst, src):
        return False
    dst.unlink()
    if os.path.isdir(src):
        shutil.copytree(src, dst, symlinks=True)
    elif os.path.exists(src):
        shutil.copy2(src, dst)
    return True


def link_status(cfg: Config, pdir: Path) -> str:
    missing, broken = 0, 0
    for item in shared_items(cfg):
        src, dst = cfg.base_dir / item, pdir / item
        if not os.path.lexists(src) or same_link(dst, src):
            continue
        if os.path.lexists(dst):
            broken += 1
        else:
            missing += 1
    parts = [f"{missing} missing" if missing else "", f"{broken} diverged" if broken else ""]
    return ", ".join(p for p in parts if p) or "ok"


def seed_config(pdir: Path) -> bool:
    target = pdir / ".claude.json"
    if target.exists():
        return False
    try:
        src = json.loads((home() / ".claude.json").read_text(encoding="utf-8"))
        if not isinstance(src, dict):
            src = {}
    except (OSError, ValueError):
        src = {}
    out = {k: src[k] for k in SEED_KEYS if k in src}
    projects = src.get("projects") if isinstance(src.get("projects"), dict) else {}
    trusted = {p: {"hasTrustDialogAccepted": True} for p, v in projects.items()
               if isinstance(v, dict) and v.get("hasTrustDialogAccepted")}
    if trusted:
        out["projects"] = trusted
    atomic_write(target, json.dumps(out, indent=2, ensure_ascii=False), 0o600)
    return True
