from __future__ import annotations

import datetime as dt
import json
import os
import shlex
import shutil
from pathlib import Path

from .config import Config, command_path, real, state_dir
from .util import atomic_write

MAP_COMPACT_AT = 5000
SESSION_DATA = ("file-history/{sid}", "tasks/session-{short}", "teams/session-{short}")


def map_path() -> Path:
    return state_dir() / "sessions.jsonl"


def record(session_id: str, name: str) -> None:
    if not session_id:
        return
    path = map_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"session_id": session_id, "profile": name,
                       "at": dt.datetime.now().isoformat(timespec="seconds")})
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    try:
        with open(path, encoding="utf-8") as f:
            count = sum(1 for _ in f)
    except OSError:
        return
    if count > MAP_COMPACT_AT:
        _compact(path)


def read_map(path: Path) -> list[dict]:
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("session_id"):
                    rows.append(row)
    except OSError:
        pass
    return rows


def _compact(path: Path) -> None:
    last = {}
    for row in read_map(path):
        last.pop(row["session_id"], None)
        last[row["session_id"]] = row
    keep = list(last.values())[-MAP_COMPACT_AT // 2:]
    atomic_write(path, "".join(json.dumps(r) + "\n" for r in keep))


def profile_of(cfg: Config, session_id: str) -> str:
    name = cfg.default
    for row in read_map(map_path()):
        if row["session_id"] == session_id:
            name = row.get("profile") or cfg.default
    return name if cfg.known(name) else cfg.default


def command_for(cfg: Config, name: str) -> str:
    for cand in (command_path(name), command_path(cfg.default)):
        if os.access(cand, os.X_OK):
            return str(cand)
    return shutil.which("claude") or "claude"


def resume_command(cfg: Config, session_id: str) -> str:
    cmd = command_for(cfg, profile_of(cfg, session_id))
    return f"{shlex.quote(cmd)} --resume {shlex.quote(session_id)}"


def copy_session_data(session_id: str, src_dir, dst_dir) -> list[Path]:
    copied: list[Path] = []
    if not session_id or real(src_dir) == real(dst_dir):
        return copied
    for pattern in SESSION_DATA:
        rel = pattern.format(sid=session_id, short=session_id[:8])
        src, dst = Path(src_dir) / rel, Path(dst_dir) / rel
        if not src.is_dir() or real(src) == real(dst):
            continue
        for root, dirs, files in os.walk(src):
            here = Path(root)
            out = dst / here.relative_to(src)
            out.mkdir(parents=True, exist_ok=True)
            for name in [*files, *(d for d in dirs if (here / d).is_symlink())]:
                target = out / name
                if os.path.lexists(target):
                    continue
                shutil.copy2(here / name, target, follow_symlinks=False)
                copied.append(target)
    return copied
