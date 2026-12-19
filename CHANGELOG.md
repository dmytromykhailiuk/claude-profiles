# Changelog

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
