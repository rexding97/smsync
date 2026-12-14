# Changelog

## 0.2.0 - 2026-12-15

Local store + views: MCPHub groups are projected onto local directories.

- A local store (`~/.local/share/smsync/store`) holds one copy of every skill in the groups you
  use; skill directories are *views* that show the skills of a list of groups.
- `groups = [...]` for the personal view (`[global]`) and for projects (`smsync.toml`); the first
  group is the primary one (new skills, deletions, instructions, MCP servers). The old single
  `group = "..."` key still works.
- Personal view uses symlinks into the store (`materialize = "link"`, or `"copy"`); project views
  always use real copies so they can be committed.
- Deleting a skill that only comes from a shared group restores it (use `exclude` to hide it).
- New commands: `smsync skill list`, `smsync skill groups NAME --add G --remove G`.
- `clients write` writes one MCP entry per group (`smsync`, `smsync-<group>`); `key ensure`
  covers the groups of all views.
- Safety: destructive steps must be seen in two consecutive daemon cycles; hub names and paths
  are validated; hub skills without SKILL.md, directories without SKILL.md and missing view
  roots are never read as deletions; binary files are never dropped or reverted by an upload
  (`sync --force-upload NAME` overrides); conflicts that cannot be uploaded write no backups.
- Removed the `push` mode.
- Migration from 0.1: identical skill directories are moved into the store and replaced by
  links without any upload or download.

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
