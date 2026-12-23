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

Environment variables read at run time:

| Variable | Effect |
|---|---|
| `CLAUDE_PROFILES_CLAUDE_BIN` | The `claude` binary used for the login check (`claude auth status --json`); default is `claude` from `PATH`. |
| `CLAUDE_PROFILES_SWITCH_FALLBACK_S` | Seconds after a switch within which a failed `claude` start falls back to the previous profile (default 30). |
| `CLAUDE_PROFILES_SWITCH_WORKING_ROTATION_S` | How long a rotation switch waits for a running turn (default 30). |
| `CLAUDE_PROFILES_SWITCH_WORKING_MANUAL_S` | How long a manual `/switch-profile` waits for a running turn (default 300). |
| `CLAUDE_PROFILES_SWITCH_HERDR_BUSY_S` | How long the switch worker waits while `herdr-agent` is busy with another switch or a Herdr restore (default 300). |
| `CLAUDE_PROFILES_SWITCH_HERDR_TIMEOUT` | Seconds the `herdr-agent switch-profile` step may take (default 7200). On expiry it gets SIGTERM, then SIGKILL after `CLAUDE_PROFILES_SWITCH_HERDR_GRACE` seconds (default 60). |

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
| `setup [--statusline full\|tag\|wrap\|none] [--plugin] [--force] [--dry-run] [--uninstall]` | Install the SessionStart hook, the status line (`wrap` keeps your own, `none` undoes it) and (`--plugin`) the `/switch-profile` plugin. |
| `run NAME -- ARGS` | Run `claude` for a profile under the switch supervisor; the `<name>-claude` commands call this. |
| `switch TARGET --session SID --pid PID [--continue] [--rotation] [--check\|--checked] [--json]` | Move a running session to another profile (what `/switch-profile` calls). `--rotation` marks a switch made by profile rotation: it waits at most 30 s, not 300 s, for running turns. `--check` only validates: it switches and writes nothing. `--checked` says the caller has just run `--check`, so a busy `herdr-agent` is left to the worker to wait for instead of being refused. A refusal in the `--json` output has `retryable`: `true` when it is only busy. |
| `bind --session SID --pid PID NAME... [--cwd DIR] [--json]` | Bind a profile set to a session for rotation (what `/bind-profiles` calls). |
| `unbind --session SID [--json]` | Remove the session's binding. |
| `bindings [--session SID] [--json]` | Show one session's binding, or all bindings. |
| `limits [--json]` | Usage snapshots of all profiles with `blocked` and `available_at`. |
| `limits report --session SID [--agent ID] [--window KIND=PCT[@ISO]]... [--exhausted] [--json]` | Record a profile's usage windows or an exhausted limit (sessions and sub-agents call this). |
| `rotation next --session SID [--json]` | Decide the next action: `none`, `switch`, `wait` or `resume`. |
| `rotation wait --session SID --target NAME --resume-at ISO [--json]` | Record that the session waits for a limit reset. |
| `rotation resumed --session SID [--json]` | Clear the recorded wait. |
| `migrate-legacy [--dry-run] [--json]` | Import the registry and session map of the old single-file `claude-profile`. |
| `statusline full\|tag\|input` | Status line command for Claude Code; `input` is a filter that puts fresh limits into the status line JSON on stdin. |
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
The switch is checked (`claude-profile switch --check`) before that question, so a refused switch leaves the turn
running.

How it works:

- `<name>-claude` runs `claude-profile run <name> -- <args>`, a small supervisor that keeps `claude` as its child.
  Ctrl+C, Ctrl+Z and window resizes reach `claude` as before; the exit code is `claude`'s.
- `/switch-profile` calls `claude-profile switch`, which checks everything first and refuses without changing
  anything when something is off. While a turn is running it is first called with `--check`, and only after that
  passes is the turn aborted and `switch --checked` run. A detached worker then switches the Herdr sub-agents (deepest first, through
  `herdr-agent switch-profile`), records the session under the new profile and stops the root `claude` with SIGTERM.
  The supervisor starts it again as `claude --resume <session-id>` under the new profile.
- Only one switch of a `herdr-agent` setup runs at a time. When another one (or a Herdr restore) holds it after the
  check, the worker retries every 2 s for up to `CLAUDE_PROFILES_SWITCH_HERDR_BUSY_S` (300 s) before giving up.
- With sub-agents the command says `Switching <N> sub-agents first; this can take a few minutes. Do not type in this
  session.` The worker log is `<state>/switch/<session-id>.log`.
- Before anything is stopped, `claude-profile switch` runs `claude auth status --json` for the target profile and
  refuses with `profile <name> is not logged in (<detail>); run <name>-claude once and log in` when it is not logged
  in or the login expires within 5 minutes. It also refuses when the target profile's `projects` is not a link to the
  shared `projects`, because the session transcript could not be resumed there; run `claude-profile ensure <name>`.
- If `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or `CLAUDE_CODE_OAUTH_TOKEN` is set in the session, it overrides the
  profile's login and the account may not change. `switch --json` then carries it in `warnings`, and the mod adds the
  warning to its message.
- The worker waits for the turn that is running to end before it stops the root: up to 300 s for a manual
  `/switch-profile`, up to 30 s for a rotation switch (`--rotation`). It reads the root pane's status from Herdr
  (`herdr pane get`), so this needs `HERDR_ENV=1`; a pane that is blocked on a dialog is not waited for.
- While the tree switches, `herdr-agent` holds a marker for the session tree until the root has been relaunched.
  `herdr-agent run` of an agent that is still on the old profile is refused with exit 2
  (`a profile switch of this session tree is in progress`); run it again after the relaunch prompt. This needs a
  herdr-agents version with `switch-profile --hold-pid` (0.6.3 or newer); with an older one the worker logs it and
  switches without the marker.
- After the restart, the root is told which sub-agents are alive and should be waited for again. Sub-agents that
  could not be switched but still run on the previous profile are named too, and so are those that could not be
  relaunched at all (resume them by hand with `claude --resume <session id>`).
- Fallback: if the relaunched `claude` exits with a non-zero code within 30 s of the switch, with no new switch
  request and without a signal from you, the supervisor starts `claude --resume <session-id>` once more on the
  previous profile with the same prompt, records the session under it, rebinds rotation to it and writes a line to the
  worker log and stderr. There is no second fallback. In a Herdr pane, if relaunching on the target fails, the worker
  relaunches on the previous profile the same way.
- If the worker fails, it logs the reason and, inside Herdr, shows a `Profile switch failed` notification.
- A session started without the supervisor (plain `claude`, or an older launcher) is relaunched in its Herdr pane when
  it runs inside Herdr; elsewhere the command refuses with `Start the session with <name>-claude to use /switch-profile.`

Limitations:

- Built-in Agent-tool sub-agents, background Bash commands and workflows of the root session do not survive the
  restart; Claude Code cannot hand them over. The picker says so before you choose.
- The target profile must already trust the folder of the root session and of every sub-agent (its own
  `.claude.json`). A subfolder of a trusted folder counts as trusted. A folder whose own settings pre-approve project
  MCP servers (`.mcp.json`, or `enableAllProjectMcpServers` / `enabledMcpjsonServers` in
  `.claude/settings.local.json`) needs an entry of its own: when a parent folder is trusted in the target profile,
  `claude-profile switch` writes that entry for the root session's folder into the profile's `.claude.json` (first
  copying the file to `.claude.json.claude-profiles.bak`, if there is no copy yet), so the project's MCP servers start
  without a separate trust prompt. The session log records `auto-trusted <folder>`, and the entry stays even if the
  switch stops after writing it. Trust of the home folder itself is never inherited this way. Without a trusted parent,
  run `<target>-claude` in that folder once and accept the trust dialog; `/switch-profile` lists the folders it
  refused for.
- Run it in the root session: in a Herdr sub-agent it refuses, because the root switches the whole tree.
- It needs a terminal session (`-p`, the SDK, the desktop app and VS Code do not list it), and refuses while a
  permission prompt or another dialog waits for an answer.

`/switch-profile NAME` (argument hint `[NAME]`) switches straight to that profile without the picker. An unknown name
prints the list of profiles and switches nothing.

## Rotating profiles on usage limits: `/bind-profiles`

`/bind-profiles [NAME...|off|status]` binds a set of profiles to the current session. When the profile in use runs out
of its usage limit, the root session switches itself to the next bound profile, round-robin, with the same mechanism
as `/switch-profile`, and continues the turn that was running.

- `/bind-profiles` with no arguments: with two profiles it binds both; with three to five it shows a multi-select of
  the others (the current profile is always first); with more it asks for names as arguments.
- `/bind-profiles work personal` binds in that order; `status` shows the binding and `off` removes it
  (`claude-profile bind`, `unbind`, `bindings`). Binding needs at least two known profiles and warns when the
  folder is not trusted in some profile (and has no trusted parent folder to inherit from) or the session has no supported transport.
- Every session, root or Herdr sub-agent, reports its profile's usage windows (`limits report`) to
  `<state>/usage/<profile>.json`. The limit belongs to the account, so a sub-agent's report is the signal for the
  root. The root polls `rotation next` every `poll_seconds` and, when its own report shows the profile blocked, right
  away. So it switches on limits spent by its sub-agents, even while it is idle itself. `KIND` is `five_hour` or
  `seven_day`. Only the root switches; sub-agents just report.
- While a permission prompt or another dialog waits for an answer in the root, the switch waits until it is answered.
- A profile is blocked when the 5-hour or 7-day window reaches `threshold_pct` and has not reset yet, or when the API
  returns a rate-limit error. Without a confirmed window an error blocks the profile for `error_cooldown_seconds`.
  A window whose reset time has passed counts as fresh; a profile with no data is available.
- `rotation next` returns `action` `none`, `switch`, `wait` or `resume` and a `reason`: `ok`, `unbound`, `switching`,
  `waiting`, `blocked`, `all_blocked` or `wait_over`. It never switches to a profile that is still blocked.
- When every bound profile is blocked, the session waits for the profile whose limit resets first
  (`rotation wait`), switches to it if needed once the reset plus `resume_margin_seconds` has passed, and then sends a
  prompt to continue (`rotation resumed`).
- A busy refusal (a switch of this session is already running, or `herdr-agent` is busy) is retried on the next poll.
  Other refusals (untrusted folder, login) make the next candidate be tried, and when all are refused the root tries
  again after 60 s, so granting trust or logging in is enough for the switch to happen. A running turn is aborted only
  after the check passes.
- A refusal is shown as a toast and logged, again only when its reason changes. `/bind-profiles status` shows the last
  refusal for each profile. `bindings` warns when a switch did not happen. Bindings live in
  `<state>/rotation/<session-id>.json`.

Limitations and risks:

- The restart loses built-in Agent-tool sub-agents, background Bash commands and workflows of the root session. Use
  Herdr agents for long work.
- A short 429 is reported like an exhausted limit, so it can cause an extra switch; it blocks the profile for only
  `error_cooldown_seconds` (15 minutes by default), not until the window resets.
- Sub-agents that stopped on an API error continue after a switch only with herdr-agents 0.6.2 or newer; older
  versions leave them waiting.
- A rotation switch waits only 30 s for the turn that is running, so a longer turn is aborted and continued after the
  restart (`--continue`).
- Binding files are small and are not removed automatically; `off` deletes them.
- The `claude plugin test` behaviour tests of the mod run locally only, not in CI.
- Rotating between several subscriptions to get around limits may conflict with Anthropic's terms of use for
  consumer plans. Check them first; the decision is yours.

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

`claude-profile setup --statusline full|tag|wrap` writes a `statusLine` entry into `<base_dir>/settings.json`, which every
profile shares.

- `full` runs the Node dashboard: profile tag, model, effort, 5h and 7d rate limits, cost, a context bar and clickable
  context breakdown pages. If Node is missing it prints only the tag.
- `tag` prints just the colored `[profile]` tag and needs no Node.
- `wrap` keeps your own status line and feeds it fresh limits (below).

If you already have a status line, `setup --statusline full|tag` refuses to replace it; `--force` saves yours and
`setup --uninstall` puts it back. A hand-edited `full` or `tag` line that also contains `|`, `;`, `&` or a newline
counts as your own.

### Fresh limits

Claude Code passes a session the limits from its own last response, so an idle session shows old figures while its
sub-agents spend the account. `full` and `statusline input` replace them with the newer figures from
`<state>/usage/<profile>.json` when there are any. Only sessions with the plugin (`setup --plugin`) report there, so
usage from claude.ai or another machine shows up after the next response of any session.

`full` is refreshed every 15 s. An entry installed earlier keeps its 60 s until you run `setup --statusline full` again.

For your own status line, run `claude-profile setup --statusline wrap` (`--dry-run` shows the change). It turns
`<command>` into `claude-profile statusline input | <command>`, with a compound command grouped in `{ }`, and sets
`refreshInterval` to at most 15. `setup --statusline none` or `setup --uninstall` restores the original. `wrap` is
refused when there is no status line or it is already `full` or `tag`.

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
| Rotation bindings | `<state>/rotation/` |
| Per-profile usage snapshots | `<state>/usage/` |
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
  "statusline": {"locale": null, "warn_pct": 60, "crit_pct": 85},
  "rotation": {"threshold_pct": 100, "poll_seconds": 15, "resume_margin_seconds": 60, "error_cooldown_seconds": 900}
}
```

`bin_dir` (optional) is where the commands are linked; it is written by the installer or `init` when it differs from `~/.local/bin`.

`rotation` (optional) tunes `/bind-profiles`: the usage percent that blocks a profile, the poll interval, the margin
after a reset before continuing, and the cooldown after an API rate-limit error. Missing or invalid keys use the values shown (`threshold_pct` must be above 0 and at most 100; the others whole numbers, `poll_seconds` at least 1).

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
claude plugin test plugin   # mod behaviour tests, local only
shellcheck install.sh bin/claude-profile-launch
```

The tests run against temporary `HOME` and XDG dirs; set `HOME` to a throwaway dir yourself if you run commands by hand.

## License

MIT
