# claude-profiles

Run Claude Code with several accounts side by side: `work-claude`, `personal-claude` and so on. Each profile gets its
own config dir (`~/.claude-<name>`) that symlinks the shared items (settings, skills, agents, commands, hooks,
plugins, projects, `CLAUDE.md`, …) back to your base `~/.claude`, so you configure Claude Code once. Logins stay
separate: Claude Code keys the macOS Keychain entry by config dir, and on Linux the login lives in
`<dir>/.credentials.json`.

## Requirements

- macOS or Linux
- `python3` ≥ 3.10 (stdlib only)
- [Claude Code](https://claude.com/claude-code) on `PATH`
- Node ≥ 18, only for the full status line

## Install

```
curl -fsSL https://raw.githubusercontent.com/dmytromykhailiuk/claude-profiles/main/install.sh | sh
```

Or from a clone:

```
git clone https://github.com/dmytromykhailiuk/claude-profiles
cd claude-profiles && ./install.sh
```

The installer copies the repo to `${XDG_DATA_HOME:-~/.local/share}/claude-profiles` and links `claude-profile` and
`claude-profile-launch` into `~/.local/bin`. Environment variables:

| Variable | Effect |
|---|---|
| `CLAUDE_PROFILE_BIN_DIR` | Where the commands are linked (default `~/.local/bin`). A non-default value is saved as `bin_dir` in `config.json`, so later `claude-profile` runs find it without the variable. |
| `CLAUDE_PROFILES_SOURCE` | Install from this local checkout instead of downloading. |
| `CLAUDE_PROFILES_TARBALL_URL` | Download this tarball instead of the `main` branch archive. |

## Quick start

```
claude-profile init --default personal   # personal-claude runs your existing ~/.claude
claude-profile add work                  # creates ~/.claude-work and the work-claude command
work-claude                              # then run /login inside it
claude-profile setup --statusline full   # session hook and the status line
claude-profile setup --plugin            # /switch-profile in every profile
```

`init` is optional: `add` runs it for you when there is no config yet (the default profile is then called
`default`). Pick a name with `--default`, and move the shared config dir with `--base-dir <dir>`; with a custom base
dir the default profile also runs with `CLAUDE_CONFIG_DIR` set.

## Commands

| Command | What it does |
|---|---|
| `init [--default NAME] [--base-dir DIR]` | Write the config and create the `<default>-claude` command. |
| `add NAME [--color C]` | Create a profile, its config dir, shared links and `NAME-claude`. |
| `remove NAME [--purge] [--yes]` | Remove the command and the profile entry; `--purge` also deletes its dir and login. |
| `list [--json]` | Profiles, config dirs, colors, logged-in accounts and link health. |
| `ensure NAME [--print-dir]` | Create or repair the shared symlinks (the launcher runs this on every start). |
| `dir NAME` | Print the profile's `CLAUDE_CONFIG_DIR` (empty for a default profile on `~/.claude`). |
| `current [--json]` | Profile of the current process, from `CLAUDE_CONFIG_DIR`. |
| `shared list\|add ITEM\|remove ITEM` | Show or change what is shared. |
| `record SESSION_ID` / `of SESSION_ID` / `cmd SESSION_ID` | Session log: record, look up, print the resume command. |
| `setup [--statusline full\|tag\|none] [--plugin] [--force] [--dry-run] [--uninstall]` | Install the SessionStart hook, the status line and (`--plugin`) the `/switch-profile` plugin. |
| `run NAME -- ARGS` | Run `claude` for a profile under the switch supervisor; the `<name>-claude` commands call this. |
| `switch TARGET --session SID --pid PID [--continue] [--json]` | Move a running session to another profile (what `/switch-profile` calls). |
| `migrate-legacy [--dry-run] [--json]` | Import the registry and session map of the old single-file `claude-profile`. |
| `statusline full\|tag` | Status line command for Claude Code. |
| `uninstall` | Remove the hook, status line and commands; keep profiles and logins. |

Colors: green, magenta, orange, blue, cyan, yellow, red. Names are lowercase letters, digits and `-`, starting with a letter.

## What is shared and what is separate

Shared by default (symlinks into the base dir): `CLAUDE.md`, `settings.json`, `keybindings.json`, `skills`, `agents`,
`commands`, `output-styles`, `hooks`, `plugins`, `projects`, `plans`.

Always separate, never shareable: `.claude.json`, `.credentials.json`, `history.jsonl`, `sessions`, `session-env`,
`shell-snapshots`, `todos`, `statsig`, `ide`, `cache`, `debug`, `file-history`, `paste-cache`, `telemetry`, `backups`,
`stats-cache.json`, `settings.local.json`.

Customize with `shared.extra` and `shared.exclude` in `config.json`, or from the CLI:

```
claude-profile shared list
claude-profile shared add rules        # share ~/.claude/rules with every profile
claude-profile shared remove plugins   # profiles get their own copy of plugins
```

Removing an item turns each profile's link into a real copy; the base dir is left untouched.

## Sessions and resuming

The SessionStart hook installed by `setup` logs which profile each session started under. To continue a session under
the account it belongs to:

```
$(claude-profile cmd <session-id>)
# ~/.local/bin/work-claude --resume <session-id>
```

`claude-profile of <session-id>` prints just the profile name (the default profile when the session is unknown).

## Switching a running session: `/switch-profile`

`/switch-profile` moves the session you are in, and every live Herdr sub-agent it started, to another profile's
account: handy when one subscription hits its limit. It keeps the same session id and history (`--resume` on the
shared `projects/` transcript); nothing is copied or forked.

Set it up once:

```
claude-profile setup --plugin
```

This adds `${XDG_DATA_HOME:-~/.local/share}/claude-profiles/plugin` (put there by the installer) to
`env.CLAUDE_CODE_PLUGIN_DIRS` in the base `settings.json`, which every profile shares. Paths already in that variable
are kept; `setup --uninstall` removes only this one. Start new sessions after that.

In a session, type `/switch-profile` and pick a profile (up to three others are offered, plus Cancel; Esc cancels).
The command runs without a model turn and works while a turn is running: it then asks
`A turn is running. Abort it and switch?` and, on yes, the turn continues on the new account after the restart.

How it works:

- `<name>-claude` runs `claude-profile run <name> -- <args>`, a small supervisor that keeps `claude` as its child.
  Ctrl+C, Ctrl+Z and window resizes reach `claude` as before; the exit code is `claude`'s.
- `/switch-profile` calls `claude-profile switch`, which checks everything first and refuses without changing
  anything when something is off. A detached worker then switches the Herdr sub-agents (deepest first, through
  `herdr-agent switch-profile`), records the session under the new profile and stops the root `claude` with SIGTERM.
  The supervisor starts it again as `claude --resume <session-id>` under the new profile.
- With sub-agents the command says `Switching <N> sub-agents first; this can take a few minutes. Do not type in this
  session.` The worker log is `<state>/switch/<session-id>.log`.
- A session started without the supervisor (plain `claude`, or an older launcher) is relaunched in its Herdr pane when
  it runs inside Herdr; elsewhere the command refuses with `Start the session with <name>-claude to use /switch-profile.`

Limitations:

- Built-in Agent-tool sub-agents, background Bash commands and workflows of the root session do not survive the
  restart; Claude Code cannot hand them over. The picker says so before you choose.
- The target profile must already trust the folder of the root session and of every sub-agent (its own
  `.claude.json`). A subfolder of a trusted folder counts as trusted, except a folder whose own settings pre-approve
  MCP servers: Claude Code asks for trust there again. Run `<target>-claude` in that folder once and accept the trust
  dialog; `/switch-profile` lists the folders it refused for and never edits another profile's `.claude.json`.
- Run it in the root session: in a Herdr sub-agent it refuses, because the root switches the whole tree.
- It needs a terminal session (`-p`, the SDK, the desktop app and VS Code do not list it), and refuses while a
  permission prompt or another dialog waits for an answer.

## Migrating from the old single-file `claude-profile`

If the earlier one-file `claude-profile` (registry in `~/.claude/shared/claude-profiles.json`, session map in
`~/.claude/shared/session-accounts.jsonl`) is installed, install this version and then run, in one go:

```
claude-profile migrate-legacy --dry-run   # shows what it would import
claude-profile migrate-legacy
```

It writes `config.json` (default profile `personal` on `~/.claude`, your other profiles with their dirs and colors,
and the extra shared links the old version made) and appends the old session map to `<state>/sessions.jsonl` without
duplicates. The old files are left in place, and running it again changes nothing. `setup` keeps an existing
`claude-profile` SessionStart hook instead of adding a second one.

The old `~/.claude/statusline/dashboard.js` status line reads the old registry, so it does not see profiles added
later. Move to this repo's status line when convenient: `claude-profile setup --statusline full --force` (your old
entry is saved and `setup --uninstall` restores it).

## Status line

`claude-profile setup --statusline full|tag` writes a `statusLine` entry into `<base_dir>/settings.json`, which every
profile shares.

- `full` runs the Node dashboard: profile tag, model, effort, 5h and 7d rate limits, cost, a context bar and clickable
  context breakdown pages. If Node is missing it prints only the tag.
- `tag` prints just the colored `[profile]` tag and needs no Node.

If you already have a status line, `setup` refuses to replace it; `--force` saves yours and `setup --uninstall` puts it back.

To embed the tag in your own status line, call it from your script:

```sh
tag=$(claude-profile statusline tag </dev/null)
printf '%s %s\n' "$tag" "$my_status"
```

## Configuration and data

| What | Path |
|---|---|
| Config | `$CLAUDE_PROFILES_CONFIG` or `${XDG_CONFIG_HOME:-~/.config}/claude-profiles/config.json` |
| State | `$CLAUDE_PROFILES_STATE` or `${XDG_STATE_HOME:-~/.local/state}/claude-profiles/` |
| Session log | `<state>/sessions.jsonl` |
| Link-repair backups | `<state>/backups/` |
| Status line cache and detail pages | `<state>/statusline/cache/`, `<state>/statusline/details/` |
| Installed settings record | `<state>/installed.json` |
| Switch requests, locks and worker logs | `<state>/switch/` |
| `/switch-profile` plugin | `${XDG_DATA_HOME:-~/.local/share}/claude-profiles/plugin` |
| Program files | `${XDG_DATA_HOME:-~/.local/share}/claude-profiles` |
| Commands | `$CLAUDE_PROFILE_BIN_DIR`, else `bin_dir` in `config.json`, else `~/.local/bin` |

```json
{
  "version": 1,
  "default_profile": "personal",
  "base_dir": "/Users/me/.claude",
  "profiles": {
    "personal": {"config_dir": "/Users/me/.claude", "color": "green"},
    "work": {"config_dir": "/Users/me/.claude-work", "color": "magenta"}
  },
  "shared": {"extra": [], "exclude": []},
  "statusline": {"locale": null, "warn_pct": 60, "crit_pct": 85}
}
```

`bin_dir` (optional) is where the commands are linked; it is written by the installer or `init` when it differs from `~/.local/bin`.

`warn_pct` and `crit_pct` set when the dashboard bars turn yellow and red; `locale` formats the dates.

## Updating and uninstalling

Update by running the installer again (the curl one-liner, or `git pull && ./install.sh`). Profiles, logins and the
config are kept.

`claude-profile uninstall` removes the hook, the status line (restoring a previous one if `--force` saved it), the
`/switch-profile` plugin entry, the `*-claude` commands and the two links. It keeps the config, state, every profile dir and the logins, and prints the
`rm -rf` for the program files. Remove one profile with `claude-profile remove NAME [--purge]`.

## Troubleshooting

- **`... is a real file/directory, not a link to ...`**: a profile has its own copy of a shared item. Move what you
  want to keep into the base dir and delete the copy; the next launch relinks it. A diverged shared *file* is merged
  automatically: the newer content wins, and the other version is saved in `<state>/backups/`. `claude-profile list`
  shows `LINKS` health per profile.
- **`command not found: claude-profile` or `work-claude`**: `~/.local/bin` is not on `PATH`. Add
  `export PATH="$HOME/.local/bin:$PATH"` to your shell profile.
- **Keychain**: on macOS each profile's login is a separate `Claude Code-credentials` Keychain entry. `remove` does not
  delete it; find it with `security dump-keychain | grep 'Claude Code-credentials'`. On Linux it is
  `<config dir>/.credentials.json`, which `remove --purge` deletes.
- **`... already exists and is not a claude-profile command`**: another program owns that `<name>-claude` command; pick another name.

## Development

```
python3 -m unittest discover -s tests -v
node --test tests/statusline.test.mjs
claude plugin validate plugin
shellcheck install.sh bin/claude-profile-launch
```

The tests run against temporary `HOME` and XDG dirs; set `HOME` to a throwaway dir yourself if you run commands by hand.

## License

MIT
