# Changelog

## 0.1.0 - 2026-12-14

First release.

- Two-way sync between a local skills directory and an MCPHub group (three-way merge,
  debounce, conflict and deletion backups, `max_delete` guard, binary-file protection).
- Per-project targets via `smsync.toml`; one daemon syncs the personal target and all
  registered projects.
- Multi-group aware deletes: removing a skill from one project only unpublishes it there.
- Group instructions pushed from a file.
- Per-machine hub key via `smsync login` (password not stored); group-scoped MCP key via
  `smsync key ensure`.
- MCP client configs for Claude Code, Kimi Code and OpenCode that reference `$SMSYNC_MCP_TOKEN`.
- systemd (Linux) and launchd (macOS) user services.
- Bundled agent skill (`skills/smsync/SKILL.md`, `smsync skill install`).
