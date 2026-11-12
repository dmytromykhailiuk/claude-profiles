# Changelog

## 0.1.0 — 2026-11-12

Initial release.

- `claude-profile` CLI: `init`, `add`, `remove`, `list`, `ensure`, `dir`, `current`, `record`, `of`, `cmd`, `shared`, `setup`, `statusline`, `uninstall`.
- One `<name>-claude` command per profile; each profile has its own config dir with shared items symlinked to the base dir.
- Session-to-profile log and `claude-profile cmd <session-id>` to resume a session under the right account.
- `setup` installs a SessionStart hook and an optional status line (`full` dashboard or one-tag `tag`); `--force` saves a foreign status line and `--uninstall` restores it.
- `install.sh` installer (curl one-liner or local checkout).
