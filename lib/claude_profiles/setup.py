from __future__ import annotations

import copy
import json
import os
import shlex
import shutil
from pathlib import Path

from .config import Config, self_command, state_dir
from .util import die, read_json, write_json

HOOK_EVENT = "SessionStart"
HOOK_MATCHER = "startup|resume|clear|compact"
STATUSLINE_MODES = ("full", "tag", "none")


def installed_path() -> Path:
    return state_dir() / "installed.json"


def _quoted_self() -> str:
    return shlex.quote(str(self_command()))


def hook_command() -> str:
    return f"{_quoted_self()} record --hook"


def statusline_entry(mode: str) -> dict:
    return {"type": "command", "command": f"{_quoted_self()} statusline {mode}", "padding": 0, "refreshInterval": 60}


def _load_installed() -> dict:
    try:
        data = read_json(installed_path())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _load_settings(path: Path) -> dict:
    try:
        data = read_json(path)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        die(f"cannot parse {path}: {e}; fix it before running setup")
    if not isinstance(data, dict):
        die(f"{path} is not a JSON object")
    return data


def _has_hook(settings: dict, command: str) -> bool:
    for entry in (settings.get("hooks") or {}).get(HOOK_EVENT) or []:
        if isinstance(entry, dict) and any(isinstance(h, dict) and h.get("command") == command
                                           for h in entry.get("hooks") or []):
            return True
    return False


def _remove_hooks(settings: dict, commands: set) -> bool:
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict) or not isinstance(hooks.get(HOOK_EVENT), list):
        return False
    changed, kept = False, []
    for entry in hooks[HOOK_EVENT]:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            kept.append(entry)
            continue
        inner = [h for h in entry["hooks"] if not (isinstance(h, dict) and h.get("command") in commands)]
        if len(inner) != len(entry["hooks"]):
            changed = True
            if not inner:
                continue
            entry = {**entry, "hooks": inner}
        kept.append(entry)
    if changed:
        if kept:
            hooks[HOOK_EVENT] = kept
        else:
            del hooks[HOOK_EVENT]
            if not hooks:
                del settings["hooks"]
    return changed


def _add_hook(settings: dict, command: str) -> None:
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        hooks = settings["hooks"] = {}
    if not isinstance(hooks.get(HOOK_EVENT), list):
        hooks[HOOK_EVENT] = []
    hooks[HOOK_EVENT].append({"matcher": HOOK_MATCHER, "hooks": [{"type": "command", "command": command}]})


def _is_ours(statusline, installed: dict) -> bool:
    if not isinstance(statusline, dict):
        return False
    if statusline == installed.get("statusline"):
        return True
    cmd = statusline.get("command")
    if not isinstance(cmd, str):
        return False
    return any(cmd.startswith(f"{prefix} statusline ") for prefix in (_quoted_self(), str(self_command())))


def _write_settings(path: Path, before: dict, after: dict, dry_run: bool) -> bool:
    if after == before:
        return False
    if dry_run:
        print(f"would write {path}:")
        print(json.dumps(after, indent=2, ensure_ascii=False))
        return True
    target = Path(os.path.realpath(path))
    mode = 0o644
    if target.exists():
        mode = target.stat().st_mode & 0o777
        bak = target.with_name(target.name + ".bak")
        if not os.path.lexists(bak):
            shutil.copy2(target, bak)
            print(f"backup: {bak}")
    write_json(target, after, mode)
    print(f"updated {path}")
    return True


def setup(cfg: Config, statusline: str | None, force: bool, dry_run: bool) -> None:
    path = cfg.base_dir / "settings.json"
    before = _load_settings(path)
    installed = _load_installed()
    after = copy.deepcopy(before)
    cmd = hook_command()
    stale = {installed.get("hook_command"), f"{self_command()} record --hook"} - {None, cmd}
    _remove_hooks(after, stale)
    if not _has_hook(after, cmd):
        _add_hook(after, cmd)

    record = {"settings": str(path), "hook_command": cmd}
    current = after.get("statusLine")
    ours = _is_ours(current, installed)
    previous = installed.get("previous_statusline")
    if statusline in ("full", "tag"):
        desired = statusline_entry(statusline)
        if current is not None and not ours and current != desired:
            if not force:
                die(f"{path} already has a statusLine that claude-profiles did not install:\n"
                    f"  {json.dumps(current)}\nrerun with --force to replace it (it is restored on uninstall)")
            previous = current
        after["statusLine"] = desired
        record["statusline"] = desired
    elif statusline == "none":
        if ours:
            if previous is not None:
                after["statusLine"] = previous
            else:
                after.pop("statusLine", None)
            previous = None
    elif ours:
        legacy = f"{self_command()} statusline "
        cmd_now = current.get("command")
        if _quoted_self() != str(self_command()) and isinstance(cmd_now, str) and cmd_now.startswith(legacy):
            mode = cmd_now[len(legacy):].strip()
            if mode in ("full", "tag"):
                after["statusLine"] = current = statusline_entry(mode)
        record["statusline"] = current
    if previous is not None:
        record["previous_statusline"] = previous

    changed = _write_settings(path, before, after, dry_run)
    if dry_run:
        if not changed:
            print(f"{path} is already up to date")
        return
    if not changed:
        print(f"{path} is already up to date")
    write_json(installed_path(), record)


def uninstall(cfg: Config, dry_run: bool) -> None:
    installed = _load_installed()
    path = Path(installed.get("settings") or cfg.base_dir / "settings.json")
    if not path.exists() and not installed:
        print("nothing to remove from settings")
        return
    before = _load_settings(path)
    after = copy.deepcopy(before)
    legacy = f"{self_command()} record --hook"
    _remove_hooks(after, {installed.get("hook_command"), hook_command(), legacy} - {None})
    if _is_ours(after.get("statusLine"), installed):
        previous = installed.get("previous_statusline")
        if previous is not None:
            after["statusLine"] = previous
        else:
            del after["statusLine"]
    changed = _write_settings(path, before, after, dry_run)
    if not changed:
        print(f"no claude-profiles entries in {path}")
    if not dry_run:
        try:
            installed_path().unlink()
        except FileNotFoundError:
            pass
