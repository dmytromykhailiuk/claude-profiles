from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import __version__, legacy, links, sessions, setup, statusline, supervisor, switch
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
    return switch.cmd_switch(a.target, a.session, a.pid, a.cont, a.json)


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
    return statusline.run(load(), a.mode)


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
    s.add_argument("--statusline", choices=setup.STATUSLINE_MODES)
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
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_switch)
    s = sub.add_parser("statusline", help="status line command for Claude Code")
    s.add_argument("mode", choices=("tag", "full"))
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
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a) or 0
    except CliError as e:
        warn(str(e))
        return e.code
