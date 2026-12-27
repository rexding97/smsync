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
| `verified` | Check the configured mode. Repeat the command to finish the switch or clear a completed journal. |

If the mode already changed and the journal is gone, check for a follow-up failure. Retry
`smsync key ensure` or `smsync sync` in Hub mode as indicated. Check any failed key revocations
on the Hub. Reissuing a completed connect can produce an “already connected” error.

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
