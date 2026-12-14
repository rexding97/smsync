# Design notes

## Goals

1. One source of truth for skills and MCP servers across machines: an MCPHub instance.
2. Projects get their own skills and MCP servers without leaking secrets into git.
3. Never lose user work: every destructive step is backed up and rate-limited.
4. Work with the clients people already use (Claude Code, Kimi Code, OpenCode) through their
   native directories and config files.
5. Zero runtime dependencies; easy for an AI agent to install and operate.

## Model

A **target** is one local skills directory paired with one MCPHub **group**:

- the personal target (`[global]` in `config.toml`), usually `~/.agents/skills` <-> `common`
- one target per registered project (`smsync.toml`), `<repo>/.agents/skills` <-> `<group>`

A hub skill belongs to a target when the target's group id is in the skill's `groupIds`.
Skills are global objects on the hub (unique by name per owner), so the same skill can be in
several targets at once; the engine never deletes a skill that another group still uses.

## Three-way merge

State per target (`~/.local/share/smsync/state/<target>.json`) stores, per skill, the hub id and
the file-digest map at the last successful sync (the *base*). MCPHub reports a sha256 digest for
every file, which equals the sha256 of the raw bytes, so local and hub content are compared
without downloading anything. See the table in the README and the docstring of `engine.py`.

Uploads are debounced: a changed skill is uploaded only after its digest is unchanged across two
daemon cycles, so half-written edits are not published.

## Hub API facts this relies on (verified 2026-12)

- `GET /api/skills` returns every skill with `groupIds` and per-file `sha256:` digests.
- `POST /api/skills` (multipart field `archive`, zip with a top-level `<name>/` dir) replaces a
  same-name skill in place: same id, publication kept, removed files disappear.
- New skills start unpublished; `PUT /api/skills/:id` needs the full publication body.
- `GET /api/skills/:id/file?path=` serves text files only.
- Skills are exposed to MCP clients only on group routes `/mcp/<group>` (not on `/mcp`), as
  `mcphub_list_skills` / `mcphub_get_skill` / `mcphub_get_skill_file` tools, depending on the
  group's `skillsDelivery`.
- Bearer keys with `accessType: all` work on the management API; group-scoped keys
  (`accessType: groups`) do not, but are accepted on their groups' MCP routes only.
- `PUT /api/groups/:id {instructions}` sets the text MCPHub sends to clients on connect.

## Keys

- **Sync key** (`smsync-sync@<host>`, access `all`): used by smsync itself. Created by
  `smsync login`; the password is used once and not stored.
- **MCP key** (`smsync-mcp@<host>`, access `groups`): scoped to exactly the groups configured on
  this machine; `smsync key ensure` keeps the scope up to date. Clients read it from
  `$SMSYNC_MCP_TOKEN`; generated config files contain only the variable name.

## Non-goals (for now)

- Managing MCP servers themselves (use the MCPHub UI; groups decide what each project sees).
- Line-level merges of skill files.
- Windows service integration.
