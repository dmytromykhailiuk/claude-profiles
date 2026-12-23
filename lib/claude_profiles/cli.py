from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
from contextlib import redirect_stderr
from pathlib import Path

from . import __version__, legacy, links, rotation, sessions, setup, statusline, supervisor, switch
from .config import (COLORS, Config, bin_dir, check_name, command_path, config_path, default_bin_dir, home,
                     install_root, launcher, load, real, state_dir)
from .util import CliError, die, same_link, warn


def _require_launcher() -> None:
    if not os.path.exists(launcher()):
        die(f"{launcher()} is missing; install claude-profiles first (install.sh)")


def _check_command_free(name: str) -> None:
    cmd = command_path(name)
    if os.path.lexists(cmd) and not same_link(cmd, launcher()):
        die(f"{cmd} already exists and is not a claude-profile command")
    other = shutil.which(f"{name}-claude")
    if other and real(other) != real(launcher()):
        die(f"{name}-claude already resolves to {other}")


def _make_command(name: str) -> Path:
    cmd = command_path(name)
    if not same_link(cmd, launcher()):
        if os.path.lexists(cmd):
            cmd.unlink()
        cmd.parent.mkdir(parents=True, exist_ok=True)
        cmd.symlink_to(launcher())
    return cmd


def _ensure_all(cfg: Config) -> None:
    for name in cfg.others():
        for p in links.ensure_links(cfg, name, cfg.profile_dir(name)):
            warn(p)


def _init(cfg: Config, default: str | None, base: str | None) -> None:
    new = default or cfg.default
    check_name(new)
    old = cfg.default
    if new != old and new in cfg.others():
        die(f"{new} is already a profile; remove it first or pick another default name")
    _require_launcher()
    _check_command_free(new)
    base_changed = False
    if base:
        base_path = os.path.abspath(os.path.expanduser(base))
        for name in cfg.others():
            if real(cfg.profile_dir(name)) == real(base_path):
                die(f"{base_path} is the config dir of profile {name}")
        base_changed = real(base_path) != real(cfg.base_dir)
        cfg.data["base_dir"] = base_path
    if new != old:
        cfg.profiles[new] = cfg.profiles.pop(old)
        cfg.data["default_profile"] = new
    cfg.profiles[new]["config_dir"] = cfg.data["base_dir"]
    explicit = os.environ.get("CLAUDE_PROFILE_BIN_DIR")
    if explicit:
        target = os.path.abspath(os.path.expanduser(explicit))
        if Path(target) == default_bin_dir():
            cfg.data.pop("bin_dir", None)
        else:
            cfg.data["bin_dir"] = target
    cfg.save()
    if new != old and same_link(command_path(old), launcher()):
        command_path(old).unlink()
        print(f"removed {command_path(old)}")
    cmd = _make_command(new)
    print(f"default profile {new}: {cfg.base_dir} ({cfg.color_of(new)})")
    print(f"command: {cmd}")
    print(f"config: {config_path()}")
    if base_changed:
        _ensure_all(cfg)


def cmd_init(a) -> None:
    _init(load(), a.default, a.base_dir)


def cmd_add(a) -> None:
    cfg = load()
    name = a.name
    check_name(name)
    if name == cfg.default:
        die(f"{name} is the default profile ({cfg.base_dir})")
    if name in cfg.others():
        die(f"profile {name} already exists")
    _check_command_free(name)
    pdir = home() / f".claude-{name}"
    if os.path.lexists(pdir) and not pdir.is_dir():
        die(f"{pdir} exists and is not a directory")
    if real(pdir) == real(cfg.base_dir):
        die(f"{pdir} is the base dir")
    _require_launcher()
    if not cfg.initialized:
        _init(cfg, None, None)
    used = {cfg.color_of(n) for n in [cfg.default, *cfg.others()]}
    color = a.color or next((c for c in COLORS if c not in used), COLORS[1])
    problems = links.ensure_links(cfg, name, pdir)
    seeded = links.seed_config(pdir)
    cfg.profiles[name] = {"config_dir": str(pdir), "color": color}
    cfg.save()
    cmd = _make_command(name)
    print(f"profile {name}: {pdir} ({color})")
    print(f"command: {cmd}")
    if seeded:
        print(f"onboarding and folder trust copied from {home() / '.claude.json'}")
    for p in problems:
        warn(p)
    print(f"next: run `{name}-claude` and log in with /login")


def _login_hint(pdir: Path | None) -> str:
    if sys.platform == "darwin":
        return ("the login stays in the macOS Keychain: find it with "
                "`security dump-keychain | grep 'Claude Code-credentials'`")
    return f"the login lives in {pdir / '.credentials.json' if pdir else '.credentials.json'}"


def cmd_remove(a) -> None:
    cfg = load()
    name = a.name
    if name == cfg.default:
        die(f"{name} is the default profile and cannot be removed")
    if name not in cfg.others():
        die(f"no profile {name}")
    pdir = cfg.profile_dir(name)
    if a.purge:
        if pdir.name != f".claude-{name}" or Path(real(pdir.parent)) != Path(real(home())) \
                or real(pdir) == real(cfg.base_dir):
            die(f"refusing to delete {pdir}: not ~/.claude-{name}")
        if not a.yes:
            if not sys.stdin.isatty():
                die("--purge deletes the profile directory with its login data; add --yes to confirm")
            if input(f"delete {pdir} (sessions history, login data)? [y/N] ").strip().lower() != "y":
                die("cancelled")
    cmd = command_path(name)
    if same_link(cmd, launcher()):
        cmd.unlink()
    del cfg.profiles[name]
    cfg.save()
    print(f"removed profile {name} and {cmd}")
    if a.purge and pdir.is_dir() and not pdir.is_symlink():
        shutil.rmtree(pdir)
        print(f"deleted {pdir}")
    else:
        print(f"kept {pdir} (use --purge to delete it)")
        print(_login_hint(pdir))


def _email(path: Path) -> str:
    try:
        return (json.loads(path.read_text(encoding="utf-8")).get("oauthAccount") or {}).get("emailAddress") or "-"
    except (OSError, ValueError, AttributeError):
        return "-"


def cmd_list(a) -> None:
    cfg = load()
    default_json = home() / ".claude.json" if cfg.launch_dir(cfg.default) is None else cfg.base_dir / ".claude.json"
    rows = [(cfg.default, f"{cfg.default}-claude", str(cfg.base_dir), cfg.color_of(cfg.default),
             _email(default_json), "-")]
    for name in cfg.others():
        pdir = cfg.profile_dir(name)
        rows.append((name, f"{name}-claude", str(pdir), cfg.color_of(name), _email(pdir / ".claude.json"),
                     links.link_status(cfg, pdir)))
    if a.json:
        keys = ("name", "command", "config_dir", "color", "email", "links")
        print(json.dumps([{**dict(zip(keys, r)), "default": r[0] == cfg.default} for r in rows], indent=2))
        return
    head = ("PROFILE", "COMMAND", "CONFIG DIR", "COLOR", "ACCOUNT", "LINKS")
    widths = [max(len(r[i]) for r in [head, *rows]) for i in range(len(head))]
    for r in [head, *rows]:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


def cmd_ensure(a) -> None:
    pdir = supervisor.ensure_profile(load(), a.name)
    if a.print_dir:
        print(pdir or "")


def cmd_run(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        die("usage: claude-profile run <name> -- <claude args>", 2)
    rest = argv[1:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    return supervisor.Supervisor(argv[0], rest).run()


def cmd_switch(a) -> int:
    return switch.cmd_switch(a.target, a.session, a.pid, a.cont, a.json, auto=a.rotation,
                             check=a.check, checked=a.checked)


def cmd_dir(a) -> None:
    cfg = load()
    if not cfg.known(a.name):
        die(f"no profile {a.name}", 2)
    print(cfg.launch_dir(a.name) or "")


def cmd_current(a) -> None:
    cur = load().current()
    print(json.dumps(cur) if a.json else cur["name"])


def _record_hook() -> None:
    try:
        if sys.stdin.isatty():
            return
        data = json.load(sys.stdin)
        sid = data.get("session_id") if isinstance(data, dict) else None
        if sid:
            sessions.record(str(sid), load().current()["name"])
    except BaseException:
        pass


def cmd_record(a) -> None:
    if not a.session_id:
        die("session id required (or --hook)")
    sessions.record(a.session_id, load().current()["name"])


def cmd_of(a) -> None:
    print(sessions.profile_of(load(), a.session_id))


def cmd_cmd(a) -> None:
    print(sessions.resume_command(load(), a.session_id))


def cmd_shared(a) -> None:
    cfg = load()
    shared = cfg.data["shared"]
    items = links.shared_items(cfg)
    if a.action == "list":
        for item in items:
            origin = "default" if item in links.DEFAULT_SHARED else "extra"
            state = "" if os.path.lexists(cfg.base_dir / item) else " (missing in base dir)"
            print(f"{item}  [{origin}]{state}")
        return
    item = a.item
    if not item:
        die(f"usage: claude-profile shared {a.action} <item>")
    links.check_item(item)
    if a.action == "add":
        if item in items:
            print(f"{item} is already shared")
            return
        if item in shared["exclude"]:
            shared["exclude"].remove(item)
        if item not in links.DEFAULT_SHARED and item not in shared["extra"]:
            shared["extra"].append(item)
        cfg.save()
        _ensure_all(cfg)
        print(f"{item} is now shared from {cfg.base_dir / item}")
        if not os.path.lexists(cfg.base_dir / item):
            print(f"{cfg.base_dir / item} does not exist yet; profiles get the link once it does (on next launch)")
        return
    if item not in items:
        die(f"{item} is not shared")
    if item == "settings.json":
        warn("settings.json is no longer shared: profiles will stop seeing the SessionStart hook and the status line "
             "that `claude-profile setup` writes only to the base settings.json")
    if item in shared["extra"]:
        shared["extra"].remove(item)
    if item in links.DEFAULT_SHARED and item not in shared["exclude"]:
        shared["exclude"].append(item)
    cfg.save()
    for name in cfg.others():
        if links.unshare(cfg, item, cfg.profile_dir(name)):
            print(f"{name}: {cfg.profile_dir(name) / item} is now a separate copy")
    print(f"{item} is no longer shared; {cfg.base_dir / item} is unchanged")


def cmd_setup(a) -> None:
    cfg = load()
    if a.uninstall:
        setup.uninstall(cfg, a.dry_run)
        return
    hook = setup.setup(cfg, a.statusline, a.force, a.dry_run, a.plugin)
    if not a.dry_run:
        print(f"SessionStart hook: {hook}" if hook else "SessionStart hook: kept the existing claude-profile hook")
        if a.plugin:
            print(f"/switch-profile plugin: {setup.plugin_dir()} (in env.{setup.PLUGIN_DIRS_VAR})")


def cmd_migrate_legacy(a) -> None:
    report = legacy.migrate(a.dry_run)
    print(json.dumps(report, indent=2) if a.json else legacy.render(report))


def cmd_statusline(a) -> int:
    if a.mode != "input":
        return statusline.run(load(), a.mode)
    try:
        cfg = load()
    except Exception:
        cfg = None
    return statusline.run_input(cfg)


def cmd_uninstall(a) -> None:
    cfg = load()
    setup.uninstall(cfg, False)
    names = {cfg.default, *cfg.others()}
    if bin_dir().is_dir():
        names |= {p.name[:-len("-claude")] for p in bin_dir().iterdir() if p.name.endswith("-claude")}
    for name in sorted(names):
        cmd = command_path(name)
        if same_link(cmd, launcher()):
            cmd.unlink()
            print(f"removed {cmd}")
    for entry in ("claude-profile-launch", "claude-profile"):
        p = bin_dir() / entry
        if p.is_symlink():
            p.unlink()
            print(f"removed {p}")
    print("kept:")
    print(f"  config: {config_path()}")
    print(f"  state: {state_dir()}")
    print(f"  default profile {cfg.default}: {cfg.base_dir}")
    for name in cfg.others():
        print(f"  profile {name}: {cfg.profile_dir(name)}")
    print(f"  logins: {_login_hint(None)}")
    print(f"the program files are in {install_root()}; delete them with `rm -rf {install_root()}`")


JSON_COMMANDS = ("bind", "unbind", "bindings", "limits", "rotation")


def json_refusal(a, msg: str, code: int = 3) -> int:
    if getattr(a, "json", False):
        print(json.dumps({"ok": False, "error": msg or "refused"}), flush=True)
    else:
        warn(msg)
    return code


def _emit(a, data, text: str) -> int:
    print(json.dumps(data) if a.json else text, flush=True)
    return 0


def _refusing(fn):
    def run(a):
        try:
            return fn(a)
        except (CliError, ValueError, OSError) as e:
            return json_refusal(a, str(e))
    return run


def _session(a) -> str:
    sid = a.session or ""
    if not sid:
        die("--session is required", 3)
    if not switch.SID_RE.match(sid):
        die(f"bad session id {sid!r}", 3)
    return sid


def _binding(sid: str) -> dict:
    binding = rotation.load_binding(sid)
    if binding is None:
        die(f"session {sid} is not bound to profiles; run claude-profile bind first", 3)
    return binding


@_refusing
def cmd_bind(a) -> int:
    sid = _session(a)
    if not a.pid or not str(a.pid).isdigit() or int(a.pid) <= 1:
        die(f"bad process id {a.pid!r}", 3)
    pid = int(a.pid)
    cfg = load()
    names = []
    for name in a.names or []:
        if "," in name:
            die(f"bad profile name {name!r}: give profiles as separate arguments, not comma-separated", 3)
        if not cfg.known(name):
            die(f"no profile {name}", 3)
        if name not in names:
            names.append(name)
    current = rotation.profile_of_env(cfg)
    if current and current not in names:
        names.insert(0, current)
    if len(names) < 2:
        die("bind needs at least two different profiles", 3)
    cwd = a.cwd or switch.proc_cwd(pid) or os.getcwd()
    warnings = []
    if switch.detect_transport(pid, os.environ) is None:
        warnings.append(f"the session cannot be switched: start it with {current or cfg.default}-claude "
                        f"(or inside a Herdr pane) for the rotation to work")
    for name in names:
        claude_json = switch.trust_file(cfg, name)
        if not switch.is_trusted(cwd, claude_json) and switch.trusted_parent(cwd, claude_json) is None:
            warnings.append(f"{cwd} is not trusted in profile {name}; run {name}-claude there once and accept "
                            f"the trust dialog")
    binding = rotation.new_binding(sid, names)
    rotation.save_binding(binding)
    for w in warnings:
        if not a.json:
            warn(w)
    return _emit(a, {"ok": True, "session_id": sid, "profiles": names, "warnings": warnings},
                 f"session {sid} bound to {', '.join(names)}")


@_refusing
def cmd_unbind(a) -> int:
    sid = _session(a)
    removed = rotation.delete_binding(sid)
    return _emit(a, {"ok": True, "session_id": sid},
                 f"session {sid} unbound" if removed else f"session {sid} was not bound")


@_refusing
def cmd_bindings(a) -> int:
    cfg = load()
    if not a.session:
        rows = rotation.list_bindings()
        text = "\n".join(f"{b['session_id']}  {', '.join(b['profiles'])}" for b in rows) or "no bound sessions"
        return _emit(a, rows, text)
    sid = _session(a)
    binding = rotation.load_binding(sid)
    poll = cfg.rotation["poll_seconds"]
    if binding is None:
        return _emit(a, {"ok": True, "bound": False, "profiles": [], "resume_at": None, "wait_target": None,
                         "last_target": None, "poll_seconds": poll, "warnings": []}, f"session {sid} is not bound")
    current = rotation.profile_of_env(cfg)
    stale = rotation.stale_switch_warning(binding, current, switch.log_path(sid), rotation.now_utc())
    warnings = [stale] if stale else []
    text = f"session {sid} bound to {', '.join(binding['profiles'])}"
    if binding["resume_at"]:
        text += f"; waiting for {binding['wait_target']} until {binding['resume_at']}"
    text = "\n".join([text, *(f"warning: {w}" for w in warnings)])
    return _emit(a, {"ok": True, "bound": True, "profiles": binding["profiles"], "resume_at": binding["resume_at"],
                     "wait_target": binding["wait_target"], "last_target": binding["last_target"],
                     "poll_seconds": poll, "warnings": warnings}, text)


@_refusing
def cmd_limits_report(a) -> int:
    sid = _session(a)
    windows = {}
    for spec in a.window or []:
        kind, pct, resets = rotation.parse_window(spec)
        windows[kind] = (pct, resets)
    cfg = load()
    profile = rotation.profile_of_env(cfg)
    if profile is None:
        return _emit(a, {"ok": True, "profile": None, "blocked": False},
                     "this config dir is not a claude-profiles profile; nothing recorded")
    now = rotation.now_utc()
    snap = rotation.report(profile, sid, a.agent or None, windows, a.exhausted, cfg.rotation, now)
    blocked = rotation.is_blocked(snap, now, cfg.rotation)
    return _emit(a, {"ok": True, "profile": profile, "blocked": blocked},
                 f"{profile}: {'blocked' if blocked else 'available'}")


@_refusing
def cmd_limits(a) -> int:
    cfg = load()
    now = rotation.now_utc()
    rows = []
    for name in [cfg.default, *cfg.others()]:
        snap = rotation.load_snapshot(name) or {}
        at = rotation.available_at(snap, now, cfg.rotation)
        rows.append({"profile": name, "updated_at": snap.get("updated_at"), "windows": snap.get("windows") or {},
                     "exhausted_at": snap.get("exhausted_at"), "reported_by": snap.get("reported_by"),
                     "blocked": at is not None, "available_at": rotation.iso(at)})
    lines = []
    for r in rows:
        wins = ", ".join(f"{k} {w.get('percent_used')}%" + (f" until {w['resets_at']}" if w.get("resets_at") else "")
                         for k, w in r["windows"].items() if isinstance(w, dict)) or "no data"
        state = f"blocked until {r['available_at']}" if r["blocked"] else "available"
        lines.append(f"{r['profile']}: {state} ({wins})")
    return _emit(a, rows, "\n".join(lines))


@_refusing
def cmd_rotation_next(a) -> int:
    sid = _session(a)
    cfg = load()
    binding = rotation.load_binding(sid)
    current = rotation.profile_of_env(cfg)
    snapshots = {}
    if binding is not None:
        binding = dict(binding, profiles=[p for p in binding["profiles"] if cfg.known(p)])
        for name in {*binding["profiles"], current} - {None}:
            snapshots[name] = rotation.load_snapshot(name)
    result = rotation.decide(binding, current, snapshots, bool(switch.lock_busy(sid)), rotation.now_utc(),
                             cfg.rotation)
    text = f"{result['action']} ({result['reason']})"
    if result["target"]:
        text += f": {result['target']}"
    if result["resume_at"]:
        text += f" at {result['resume_at']}"
    return _emit(a, result, text)


@_refusing
def cmd_rotation_wait(a) -> int:
    sid = _session(a)
    if not a.target:
        die("--target is required", 3)
    when = rotation.parse_iso(a.resume_at)
    if when is None:
        die(f"bad --resume-at {a.resume_at!r}: use an ISO time", 3)
    binding = _binding(sid)
    if not load().known(a.target):
        die(f"no profile {a.target}", 3)
    rotation.set_wait(binding, a.target, when)
    return _emit(a, {"ok": True}, f"waiting for {a.target} until {rotation.iso(when)}")


@_refusing
def cmd_rotation_resumed(a) -> int:
    sid = _session(a)
    rotation.clear_wait(_binding(sid))
    return _emit(a, {"ok": True}, f"session {sid} resumed")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="claude-profile",
                                description="Run Claude Code with several accounts that share one global config.")
    p.add_argument("--version", action="version", version=f"claude-profiles {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init", help="write the config and create the <default>-claude command")
    s.add_argument("--default", help="name of the default profile (uses the base dir)")
    s.add_argument("--base-dir", help="the shared config dir (default ~/.claude)")
    s.set_defaults(fn=cmd_init)
    s = sub.add_parser("add", help="create a profile and its <name>-claude command")
    s.add_argument("name")
    s.add_argument("--color", choices=COLORS)
    s.set_defaults(fn=cmd_add)
    s = sub.add_parser("remove", help="remove a profile command (and with --purge its directory)")
    s.add_argument("name")
    s.add_argument("--purge", action="store_true")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_remove)
    s = sub.add_parser("list", help="list profiles, their accounts and link health")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser("ensure", help="create or repair the shared symlinks of a profile")
    s.add_argument("name")
    s.add_argument("--print-dir", action="store_true")
    s.set_defaults(fn=cmd_ensure)
    s = sub.add_parser("dir", help="print a profile's CLAUDE_CONFIG_DIR (empty for the default profile)")
    s.add_argument("name")
    s.set_defaults(fn=cmd_dir)
    s = sub.add_parser("current", help="print the profile of this process (from CLAUDE_CONFIG_DIR)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_current)
    s = sub.add_parser("record", help="remember which profile a session belongs to")
    s.add_argument("session_id", nargs="?")
    s.add_argument("--hook", action="store_true", help="read session_id from the SessionStart hook JSON on stdin")
    s.set_defaults(fn=cmd_record)
    s = sub.add_parser("of", help="print the profile of a session (the default profile when unknown)")
    s.add_argument("session_id")
    s.set_defaults(fn=cmd_of)
    s = sub.add_parser("cmd", help="print the command that resumes a session under its profile")
    s.add_argument("session_id")
    s.set_defaults(fn=cmd_cmd)
    s = sub.add_parser("shared", help="list or change the items shared from the base dir")
    s.add_argument("action", choices=("list", "add", "remove"))
    s.add_argument("item", nargs="?")
    s.set_defaults(fn=cmd_shared)
    s = sub.add_parser("setup", help="install the SessionStart hook, optionally the status line and the /switch-profile plugin")
    s.add_argument("--statusline", choices=setup.STATUSLINE_MODES,
                   help="full or tag: our status line; wrap: keep your own and feed it fresh limits; none: undo")
    s.add_argument("--force", action="store_true", help="replace a status line that is not ours")
    s.add_argument("--plugin", action="store_true",
                   help="load the /switch-profile plugin in every profile (env.CLAUDE_CODE_PLUGIN_DIRS)")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--uninstall", action="store_true", help="remove only what setup installed")
    s.set_defaults(fn=cmd_setup)
    s = sub.add_parser("migrate-legacy", help="import the old single-file claude-profile registry and session map")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_migrate_legacy)
    s = sub.add_parser("run", help="run claude for a profile under the switch supervisor: run <name> -- <args>")
    s.add_argument("name")
    s.add_argument("args", nargs=argparse.REMAINDER)
    s = sub.add_parser("switch", help="switch a running session and its Herdr sub-agents to another profile")
    s.add_argument("target")
    s.add_argument("--session", default="", help="session id of the running session")
    s.add_argument("--pid", default="", help="pid of the session's claude process")
    s.add_argument("--continue", dest="cont", action="store_true", help="the current turn was aborted; continue it")
    s.add_argument("--rotation", action="store_true",
                   help="the switch comes from the profile rotation: wait up to 30 s, not 300 s, for running turns")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="only validate; switch nothing")
    mode.add_argument("--checked", action="store_true",
                      help="the caller has just run --check: wait for a busy herdr-agent instead of refusing")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_switch)
    s = sub.add_parser("bind", help="bind a session to profiles it rotates through when usage limits run out")
    s.add_argument("names", nargs="*", metavar="NAME")
    s.add_argument("--session", default="")
    s.add_argument("--pid", default="")
    s.add_argument("--cwd", default="")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_bind)
    s = sub.add_parser("unbind", help="remove the profile binding of a session")
    s.add_argument("--session", default="")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_unbind)
    s = sub.add_parser("bindings", help="show the profile binding of a session (or all bindings)")
    s.add_argument("--session", default="")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_bindings)
    s = sub.add_parser("limits", help="show the usage limit snapshots of all profiles")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_limits)
    lim = s.add_subparsers(dest="limits_cmd")
    r = lim.add_parser("report", help="record the usage limits of the profile of this process")
    r.add_argument("--session", default="")
    r.add_argument("--agent", default="")
    r.add_argument("--window", action="append", default=[], metavar="KIND=PCT[@ISO]")
    r.add_argument("--exhausted", action="store_true")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_limits_report)
    s = sub.add_parser("rotation", help="profile rotation decisions for a bound session")
    rot = s.add_subparsers(dest="rotation_cmd", required=True)
    r = rot.add_parser("next", help="decide whether the session should switch, wait or resume")
    r.add_argument("--session", default="")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_rotation_next)
    r = rot.add_parser("wait", help="record that the session waits for a profile's limits to reset")
    r.add_argument("--session", default="")
    r.add_argument("--target", default="")
    r.add_argument("--resume-at", default="")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_rotation_wait)
    r = rot.add_parser("resumed", help="clear the wait of a session after it resumed")
    r.add_argument("--session", default="")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_rotation_resumed)
    s = sub.add_parser("statusline", help="status line command for Claude Code")
    s.add_argument("mode", choices=("tag", "full", "input"),
                   help="tag: the profile name; full: the dashboard; input: a filter that puts the profile's fresh "
                        "limits into the status line JSON on stdin")
    s.set_defaults(fn=cmd_statusline)
    s = sub.add_parser("uninstall", help="remove the hook, status line and commands; keep profiles and logins")
    s.set_defaults(fn=cmd_uninstall)
    return p


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["record"] and "--hook" in argv:
        _record_hook()
        return 0
    if argv[:1] == ["switch-worker"]:
        if len(argv) != 2:
            warn("usage: claude-profile switch-worker <session_id>")
            return 2
        return switch.run_worker(argv[1])
    if argv[:1] == ["run"]:
        try:
            return cmd_run(argv[1:])
        except CliError as e:
            warn(str(e))
            return e.code
    if argv[:1] and argv[0] in JSON_COMMANDS and "--json" in argv:
        err = io.StringIO()
        try:
            with redirect_stderr(err):
                a = build_parser().parse_args(argv)
        except SystemExit as e:
            if not e.code:
                raise
            lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
            msg = lines[-1] if lines else "bad arguments"
            print(json.dumps({"ok": False, "error": msg}), flush=True)
            return 3
    else:
        a = build_parser().parse_args(argv)
    try:
        return a.fn(a) or 0
    except CliError as e:
        warn(str(e))
        return e.code
