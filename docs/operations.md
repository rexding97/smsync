# Operations and recovery

For the design and sync algorithm, see [design notes](design.md). The
[Chinese recovery guide](sync-safety.zh-CN.md) also covers project copies and binary files.

## Switching backends

Preview the intended direction. The connect preview may authenticate to list groups, skills
and servers. It does not create a key or apply changes. The disconnect preview can download
file contents to verify them. A successful preview does not reserve a revision.

```bash
smsync status --json
smsync hub connect https://mcphub.example.com --dry-run
# Run the following preview when already connected.
smsync hub disconnect --dry-run
```

1. Check the target group, shared servers and differing skills. Resolve a server name collision
   by renaming it or keeping that server local. Inspect the names of environment variables
   and headers that would be shared. Confirm only the intended uploads.
2. Reissue the chosen command without `--dry-run`. For unattended runs, `--yes` accepts the plan.
   A skill conflict on connect requires a choice, such as `--prefer local` or `--prefer hub`.
   The losing content must be recoverable. Keep a matching copy of binaries that the Hub
   cannot serve. Choose `--revoke` only to remove this machine's Hub keys after disconnect.
3. Check `smsync status --json`. A completed migration has `migration` set to `null`. Check
   the resulting mode and `recovery.paused`, then run `smsync sync --dry-run` and
   `smsync mcp tools GROUP`. Check the agent entries if the endpoint changed.

### MCPHub v1.4.3 migration and routes

New groups carry their description, instructions, plugin name and delivery mode (default
`off`). New bindings carry aliases, tool naming, pins, prompt and resource selections.
Existing Hub groups retain their settings. The local gateway exposes tools and honors
aliases and `preserveToolNames`. Pins, prompts, resources, session options, keep-alive,
protocol negotiation and on-demand settings are stored for migration back to a Hub.

A restricted configuration, hidden headers or environment variables, a route server or
unsupported server policies can prevent a complete migration. Keep these servers on the
Hub. On connect, use `--keep-local NAME` for local servers that need private configuration.
If a shared server was created but its values cannot be verified, the local server stays
in place. Inspect the migration journal before retrying or cancelling.

For a Hub route, send one `X-MCP-Route` header on the HTTP tool request. The route is a
single printable ASCII value of up to 256 characters without commas. It applies to all
Hub tool calls in that request, including a JSON-RPC batch. Discovery and local servers
receive no forwarded route. Without a header, MCPHub applies its default route, if any.

### Reading a tool conflict

`TOOLS CONFLICT common/repo local=['search'] hub=['read']` means this machine and the
Hub expose different tools for the same binding. A list comparison shows additions and
removals going from local to Hub. `all` includes future tools and `[]` enables none.
The order of explicit names and repeated names have no effect.

| Preference | Connect | Disconnect |
| --- | --- | --- |
| `--prefer-tools hub` | Keep existing Hub lists | Copy the Hub lists onto this machine |
| `--prefer-tools local` | Update shared lists for every machine using these groups | Keep existing local lists |

The preference covers **all** conflicting bindings in the plan. For mixed choices, align
individual groups first and preview again. A missing binding is copied automatically.
Unresolved tool conflicts return 3 even with `--yes`. Use `--prefer local|hub` separately
for skill contents. For non-interactive password input, supply `--username NAME --password-stdin`.

## Interrupted migrations

An active journal at `<data>/state/migration.json` pauses other writers, including daemon
cycles. The offline status command reports its direction and step. Keep the journal, store,
config and backups. Fix the reported problem, preview again and repeat the original
command with the same Hub, sharing rules and preference. A retry reads the current state
and adopts completed work. Remote changes can persist between attempts.

| Last recorded step | What to check |
| --- | --- |
| `started`, `groups`, `skills`, `servers` | Check access to the original Hub. Compare group names, published skills and server bindings before retrying. |
| `writing`, `files` | Check free space and local changes. Save new edits outside synced directories before retrying disconnect. |
| `cancelling` | Verify backups again with `smsync hub cancel --dry-run` and finish the offline restore. |
| `verified` | Check the configured mode. Repeat the command to finish the switch or clear a completed journal. |

If the mode already changed and the journal is gone, check for a follow-up failure. Retry
`smsync key ensure` or `smsync sync` in Hub mode as indicated. Check any failed key revocations
on the Hub. Reissuing a completed connect can produce an “already connected” error.

### Cancel before the backend switch

Run these commands on the original machine using the same config directory, store and exclusions.
While a migration is pending, `doctor` stops after local diagnostics. `status --json` includes
a `next_steps` list with guidance.

```bash
smsync status
smsync hub cancel --dry-run
# After reviewing the affected skills, state files and confirmed Hub changes
smsync hub cancel --yes
smsync sync --dry-run
```

Cancellation works offline. The final sync preview needs the Hub in Hub mode. If a daemon
is running, normal cycles resume once the journal clears. Pause it first to inspect the
restored files before any sync.

SMsync verifies the entire recovery set before restoring local files. The original snapshots
remain in the backup directory printed by the preview. A new skill loses only the files
downloaded by the migration. Excluded files stay in place. If a file has unexpected contents,
save edits separately and compare it with the original backup. Restore any damaged backup from
a trusted copy and repeat the preview. Keep the journal until recovery succeeds.

Hub groups, skills, publications, server changes and key rotations remain in effect. The
confirmed actions can omit a request interrupted before its response was recorded. Check the
Hub when it becomes reachable. Review unused machine keys and sign in again if the previous
key was revoked. After a completed backend switch or for a 0.9.0 journal without a snapshot,
repeat the original migration command with its original options.

## Paused skills and local backups

A skipped connection conflict stays paused even after a restart. Compare local files with
the Hub copy and preserve any edits elsewhere. Use `smsync sync --dry-run --resume NAME`
before `smsync sync --resume NAME`. The original Hub skill ID must be visible in a subscribed
group. First contact can download the Hub copy and replace local files. Other skills in
scope are processed as usual. A preview leaves the pause in place.

The data directory defaults to `~/.local/share/smsync`. Check `backups/` for time-stamped
directories ending in `-connect`, `-disconnect`, `-import`, `-update`, `-mcp-json` or
`-client-config`. Keep configuration backups private. They may include credentials.
Directory archives also contain files excluded from sync. Compare a backup outside synced
paths before restoring files. Preview again before publishing the restored version.

## Import cleanup and tool discovery

If a user entry changes between scanning and cleanup, `import mcp` leaves that entry in the
client and returns 2. Other unchanged entries may already have moved. Compare the client
entry with the imported server and rerun `smsync import mcp --dry-run`. Use `--keep` when
you intend to keep both. JSON and TOML writes also check the source bytes after backup.
Claude Code uses its CLI, so avoid simultaneous edits while the CLI runs.

A running gateway retains the last successfully discovered names of each upstream for
collision checks across failed refreshes. List and call both reject known ambiguous names.
A successful refresh replaces these names. Restarting the gateway or replacing the upstream
clears that memory. Check the group with all servers online before relying on a fresh gateway.

## Routine checks

- The daemon holds `daemon.lock` for its lifetime. It takes the writer lock only during a
  cycle. Retry a busy writer after the active operation finishes. Leave lock files in place.
- Sync returns 0 on success, 1 on a command error, 2 on an operation failure and 3 when
  actions are blocked. A failure takes precedence. Check stderr before retrying. Other
  actions may have succeeded. Skill updates and imports also flag unresolved conflicts.
- `curl http://127.0.0.1:27027/healthz` reads aggregate counters for this gateway instance.
  `active` counts in-flight tool calls. `calls` and `errors` count attempts and errors.
  `discovery_errors` includes timeouts and name conflicts. `upstreams` counts configured
  local servers and instantiated Hub group clients. A healthy HTTP listener can still
  have unavailable upstreams. Check `smsync mcp tools GROUP` and `<data>/logs/mcp-SERVER.log`.

## Release verification

Set the same version in `src/smsync/__init__.py`, `.claude-plugin/plugin.json` and the
release heading in `CHANGELOG.md`. Build into an empty directory and check the proposed
tag before pushing. For version 0.9.2 run

```bash
uv build --out-dir dist/0.9.2
python tests/check_release.py dist/0.9.2 --tag v0.9.2
```

The check compares packaged modules, documentation and Skill bytes with the checkout.
It installs the wheel offline under a temporary home and exercises documented commands,
including `smsync skill install`. The CI and publishing workflows run this check for each
build. An extra distribution or a version mismatch stops publication. Review changes
to documented behavior separately.
