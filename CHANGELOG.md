# Changelog

## 0.4.0 — 2026-12-23

- Profile rotation: a busy refusal (another switch is running) is retried on the next poll instead of after 5 minutes;
  other refusals are retried after 60 s. A running turn is aborted only after the switch passes a check.
  `/bind-profiles status` shows the last refusal, and a repeated one is not shown again.
- Profile rotation starts again at the next turn after a failed `bindings` call or a changed session id.
- `switch --check` validates without switching, `switch --checked` follows it, and a JSON refusal has `retryable`.
- The switch worker waits for a busy `herdr-agent` up to `CLAUDE_PROFILES_SWITCH_HERDR_BUSY_S` (300 s).
- The status line shows the profile's fresh usage limits, so an idle session follows what its sub-agents spend:
  `statusline full` (refreshed every 15 s after `setup --statusline full` is run again) and the new filter
  `statusline input`.
- `setup --statusline wrap` keeps your own status line and feeds it those limits; `none` and `--uninstall` restore it.
- A hand-edited `full` or `tag` status line that also contains `|`, `;`, `&` or a newline now counts as your own.

## 0.3.2 — 2026-12-21

- `claude-profile switch` no longer refuses a folder with pre-approved project MCP servers when a parent folder (other
  than the home folder) is trusted in the target profile: it writes the folder's trust entry into that profile's
  `.claude.json`, keeping a `.claude.json.claude-profiles.bak` copy, and logs `auto-trusted`. `bind` no longer warns
  about such a folder.
- The sub-agent hints shown after a relaunch (profile switch, limit reset) add `--close` to `herdr-agent wait` and
  `herdr-agent send ... --wait`, so a finished agent's tab is closed.

## 0.3.1 — 2026-12-20

- `claude-profile switch` checks the target profile's login (`claude auth status --json`, 15 s timeout) before it stops
  anything and refuses with `profile <name> is not logged in (...)`. `CLAUDE_PROFILES_CLAUDE_BIN` picks the binary.
- It also refuses when the target profile's `projects` is not a link to the shared `projects`.
- Fallback: when `claude` exits with a non-zero code within `CLAUDE_PROFILES_SWITCH_FALLBACK_S` (30 s) of a switch, the
  supervisor resumes the session once on the previous profile and rebinds rotation to it. In a Herdr pane the worker
  does the same when the relaunch on the target fails. The fallback prompt says the relaunch on the target failed and
  the session runs on the previous profile, and keeps the sub-agent instructions.
- `switch --rotation` (passed by the mod for rotation switches): the worker waits 30 s instead of 300 s for the running
  turn (`CLAUDE_PROFILES_SWITCH_WORKING_ROTATION_S`, `..._MANUAL_S`), reading the root pane's status from Herdr.
- The worker holds the herdr-agents tree marker (`switch-profile --hold-pid`, `--release`, `--working-timeout`) until
  the root is relaunched, so new sub-agents are refused instead of starting on the old profile. It detects older
  herdr-agents without these flags and calls them as before.
- The prompt after the restart names live, still-on-the-previous-profile and dead sub-agents; the result has a `live`
  list (computed from `switched` and `failed` for an older herdr-agents).
- `switch --json` and the `/switch-profile` message carry `warnings` when `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`
  or `CLAUDE_CODE_OAUTH_TOKEN` overrides the profile login.
- A failed worker shows a Herdr notification and logs the reason. The `herdr-agent switch-profile` timeout is 7200 s
  by default and ends with SIGTERM, then SIGKILL after `CLAUDE_PROFILES_SWITCH_HERDR_GRACE` (60 s). A `herdr-agent`
  refusal (exit 8, or 3 for an older one) is logged as a refusal and sends no `--release`, since it leaves no marker.

## 0.3.0 — 2026-12-19

- `/bind-profiles [NAME...|off|status]`: bind a set of profiles to a session; when the current profile hits its 5-hour
  or 7-day limit (or the API reports a rate limit), the root session switches to the next bound profile, round-robin,
  and continues the turn. If all are blocked it waits for the earliest reset and then continues.
- `/switch-profile NAME` switches without the picker.
- CLI: `bind`, `unbind`, `bindings`, `limits`, `limits report`, `rotation next`, `rotation wait`, `rotation resumed`;
  new `rotation` block in `config.json`; state in `<state>/rotation/` and `<state>/usage/`.
- Sub-agents that stopped on an API error continue after a switch with herdr-agents 0.6.2 or newer.
- Known limits: a restart loses built-in Agent-tool sub-agents and background Bash; a short 429 blocks a profile for
  15 minutes; the plugin behaviour tests run locally only; check Anthropic's terms of use before rotating
  subscriptions.

## 0.2.0 — 2026-12-19

- `/switch-profile`: a Claude Code plugin (`plugin/`) that moves the running session and its live Herdr sub-agents to
  another profile, keeping the session id and history. It runs without a model turn, offers to abort a running turn
  and continue it after the restart, and refuses in a sub-agent or while a dialog waits.
- `<name>-claude` now runs `claude-profile run <name> -- <args>`, a supervisor that restarts `claude` with
  `--resume` on the new profile after a switch.
- `claude-profile switch` (checks first, then a detached worker) and `claude-profile migrate-legacy` (imports the old
  single-file version's registry and session map).
- `setup --plugin` adds the plugin to `env.CLAUDE_CODE_PLUGIN_DIRS` in the base `settings.json`, keeping other paths;
  `setup --uninstall` and `uninstall` remove only it. The installer ships the plugin in the program files.
- `setup` no longer adds a second SessionStart hook when a `claude-profile` hook is already there.

## 0.1.0 — 2026-11-12

Initial release.

- `claude-profile` CLI: `init`, `add`, `remove`, `list`, `ensure`, `dir`, `current`, `record`, `of`, `cmd`, `shared`, `setup`, `statusline`, `uninstall`.
- One `<name>-claude` command per profile; each profile has its own config dir with shared items symlinked to the base dir.
- Session-to-profile log and `claude-profile cmd <session-id>` to resume a session under the right account.
- `setup` installs a SessionStart hook and an optional status line (`full` dashboard or one-tag `tag`); `--force` saves a foreign status line and `--uninstall` restores it.
- `install.sh` installer (curl one-liner or local checkout).
