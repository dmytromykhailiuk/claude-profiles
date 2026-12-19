# Changelog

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
