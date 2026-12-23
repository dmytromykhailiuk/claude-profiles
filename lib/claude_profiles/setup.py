from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
from pathlib import Path

from .config import Config, install_root, self_command, state_dir
from .util import die, read_json, warn, write_json

HOOK_EVENT = "SessionStart"
HOOK_MATCHER = "startup|resume|clear|compact"
STATUSLINE_MODES = ("full", "tag", "wrap", "none")
REFRESH_SECONDS = {"full": 15, "tag": 60, "wrap": 15}
WRAPPED_RE = re.compile(r"""((?:'[^']*'|"[^"]*"|\\.|[^\s'"\\|;&])+)\s+statusline\s+input\b[^|;&\n]*\|(?![|&]) ?""")
PLUGIN_DIRS_VAR = "CLAUDE_CODE_PLUGIN_DIRS"


def installed_path() -> Path:
    return state_dir() / "installed.json"


def _quoted_self() -> str:
    return shlex.quote(str(self_command()))


def hook_command() -> str:
    return f"{_quoted_self()} record --hook"


def statusline_entry(mode: str) -> dict:
    return {"type": "command", "command": f"{_quoted_self()} statusline {mode}", "padding": 0,
            "refreshInterval": REFRESH_SECONDS[mode]}


def _grouped(command: str) -> str:
    return f"{{\n{command}\n}}" if re.search(r"[;&\n]|\|\|", command) else command


def _ungrouped(piped: str) -> str:
    inner = piped[2:-2]
    if len(piped) > 4 and piped.startswith("{\n") and piped.endswith("\n}") and not re.search(r"^\s*}", inner, re.M):
        return inner
    return piped


def _wrapped_match(statusline) -> re.Match | None:
    command = statusline.get("command") if isinstance(statusline, dict) else None
    match = WRAPPED_RE.match(command) if isinstance(command, str) else None
    if match is None or not command[match.end():].strip():
        return None
    try:
        words = shlex.split(match.group(1))
    except ValueError:
        return None
    return match if len(words) == 1 and os.path.basename(words[0]) == "claude-profile" else None


def wrap(statusline: dict) -> dict:
    match = _wrapped_match(statusline)
    command = statusline["command"]
    if match is not None:
        return {**statusline, "command": _quoted_self() + command[match.end(1):]}
    interval = statusline.get("refreshInterval")
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or interval <= 0:
        interval = REFRESH_SECONDS["wrap"]
    return {**statusline, "command": f"{_quoted_self()} statusline input | {_grouped(command)}",
            "refreshInterval": min(interval, REFRESH_SECONDS["wrap"])}


def unwrap(statusline: dict, previous) -> dict:
    piped = statusline["command"][_wrapped_match(statusline).end():]
    command = _ungrouped(piped)
    original = previous.get("command") if isinstance(previous, dict) else None
    if isinstance(original, str) and (original == command or _grouped(original) == piped):
        return previous
    return {**statusline, "command": command}


def plugin_dir() -> Path:
    return install_root() / "plugin"


def _same_dir(entry: str, path: str) -> bool:
    return os.path.normpath(os.path.expanduser(entry)) == os.path.normpath(path)


def _plugin_entries(settings: dict) -> list:
    env = settings.get("env")
    raw = env.get(PLUGIN_DIRS_VAR) if isinstance(env, dict) else None
    return [e for e in raw.split(":") if e] if isinstance(raw, str) else []


def _add_plugin(settings: dict, path: str) -> None:
    entries = _plugin_entries(settings)
    if any(_same_dir(e, path) for e in entries):
        return
    env = settings.get("env")
    if not isinstance(env, dict):
        env = settings["env"] = {}
    env[PLUGIN_DIRS_VAR] = ":".join([*entries, path])


def _remove_plugin(settings: dict, paths: set) -> None:
    env = settings.get("env")
    if not isinstance(env, dict) or not isinstance(env.get(PLUGIN_DIRS_VAR), str):
        return
    entries = _plugin_entries(settings)
    kept = [e for e in entries if not any(_same_dir(e, p) for p in paths)]
    if len(kept) == len(entries):
        return
    if kept:
        env[PLUGIN_DIRS_VAR] = ":".join(kept)
    else:
        del env[PLUGIN_DIRS_VAR]
        if not env:
            del settings["env"]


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


def _has_profile_hook(settings: dict) -> bool:
    for entry in (settings.get("hooks") or {}).get(HOOK_EVENT) or []:
        if isinstance(entry, dict) and any(isinstance(h, dict) and "claude-profile" in str(h.get("command"))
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
    for prefix in (f"{_quoted_self()} statusline ", f"{self_command()} statusline "):
        if cmd.startswith(prefix):
            args = cmd[len(prefix):]
            return args.split()[:1] in (["full"], ["tag"]) and not re.search(r"[|;&\n]", args)
    return False


def _check_wrappable(path: Path, statusline, ours: bool) -> None:
    if statusline is None:
        die(f"{path} has no statusLine to wrap; use --statusline full or --statusline tag")
    command = statusline.get("command") if isinstance(statusline, dict) else None
    if not isinstance(command, str) or not command.strip():
        die(f"the statusLine in {path} has no command to wrap:\n  {json.dumps(statusline)}")
    if ours:
        die(f"the statusLine in {path} is already the claude-profiles one ({command}); "
            f"`statusline full` shows fresh limits without wrap")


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


def setup(cfg: Config, statusline: str | None, force: bool, dry_run: bool, plugin: bool = False) -> str | None:
    path = cfg.base_dir / "settings.json"
    before = _load_settings(path)
    installed = _load_installed()
    after = copy.deepcopy(before)
    cmd = hook_command()
    stale = {installed.get("hook_command"), f"{self_command()} record --hook"} - {None, cmd}
    _remove_hooks(after, stale)
    own_hook = _has_hook(after, cmd)
    if not own_hook and not _has_profile_hook(after):
        _add_hook(after, cmd)
        own_hook = True

    record = {"settings": str(path)}
    if own_hook:
        record["hook_command"] = cmd
    current = after.get("statusLine")
    wrapped = _wrapped_match(current) is not None
    ours = wrapped or _is_ours(current, installed)
    previous = installed.get("previous_statusline")
    if wrapped and statusline is not None:
        previous = unwrap(current, previous)
    if statusline == "wrap":
        if not wrapped:
            _check_wrappable(path, current, ours)
            previous = current
        after["statusLine"] = record["statusline"] = wrap(current)
    elif statusline in ("full", "tag"):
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
    plugin_path = str(plugin_dir())
    if plugin:
        if not os.path.isdir(os.path.join(plugin_path, ".claude-plugin")):
            warn(f"{plugin_path} holds no plugin yet; run install.sh to put it there")
        _add_plugin(after, plugin_path)
        record["plugin_dir"] = plugin_path
    elif installed.get("plugin_dir") and any(_same_dir(e, installed["plugin_dir"]) for e in _plugin_entries(after)):
        record["plugin_dir"] = installed["plugin_dir"]

    changed = _write_settings(path, before, after, dry_run)
    if dry_run:
        if not changed:
            print(f"{path} is already up to date")
        return cmd if own_hook else None
    if not changed:
        print(f"{path} is already up to date")
    write_json(installed_path(), record)
    return cmd if own_hook else None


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
    _remove_plugin(after, {installed.get("plugin_dir"), str(plugin_dir())} - {None})
    current, previous = after.get("statusLine"), installed.get("previous_statusline")
    if _wrapped_match(current) is not None:
        after["statusLine"] = unwrap(current, previous)
    elif _is_ours(current, installed):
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
