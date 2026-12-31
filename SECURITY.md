# Security and privacy

[Home](README.md) · [中文首页](README.zh-CN.md) · [History access](docs/history.md#authorizing-a-handoff)

## Report a sensitive issue

Keep real conversations, credentials, tool output and access details out of
public issues and pull requests. If the repository's Security tab offers
private vulnerability reporting, use it. Otherwise, ask the maintainer for
a private contact channel without posting sensitive details.

Include the version or commit, operating system, client, a minimal example
made from synthetic data, and the expected and observed behavior. Replace
session IDs, usernames, machine names, private paths and project names.
Review even masked examples before sharing. No public response timeline
or supported-version policy has been established.

## Starting sessions

Sending a task or a verified handoff starts a new model turn and may incur
charges. Auto-launch starts off. It applies to one-time handoffs too when
enabled. Masking is best effort. Review a final with `:cs handoff show` and
use manual launch if it could contain private data. No history grant is
copied. A new session shares the working directory, so avoid simultaneous
edits from the source. The source journal records launch status, IDs, model
and effort. The receiving client may keep the full submitted prompt.

Use trusted local Python, Codex, Node.js, Paseo and terminal installations.
The bridge uses the local owner socket and passes the prompt through stdin.
An unavailable Paseo installation can select native Codex in automatic
backend mode. Select `:cs launch mode paseo` to disallow that fallback.

## Local files

By default, data lives under `$CODEX_HOME/session-controls/`, usually
`~/.codex/session-controls/`. If only the old `$CODEX_HOME/vcc/` exists,
the tool reuses it. `CODEX_SESSION_CONTROLS_HOME` overrides the data root.
The legacy `VCC_HOME` override still works when the newer override is unset.
Run `:cs doctor` to check the active path.

| Relative location | What may be stored |
| --- | --- |
| `defaults.json` and `sessions/<id>.json` | Defaults, model prefixes, per-session settings and plain-text pinned rules |
| `sessions/<id>.sqlite3` | Plain-text messages, notes, snapshots, model label, usage, rollout locations and history index |
| `storage.json` and `sessions/<id>.retired` | Cleanup policy, protected IDs, automatic run statistics, retirement times, ID bounds and available cursor fingerprints |
| `shared/` | Notes explicitly saved in project or global scope |
| `history/catalog.sqlite3` | Relationships and scopes for history grants |
| `history/archives/` | Optional masked copies of verified events |
| `handoffs/` | Summaries, final replies, older versions and recovery drafts |
| `diagnostics/` | Last hook failure event, error category and timestamp |
| `pirten/` | Reminder logs containing thread and turn IDs, child agent paths, counts, times and outcomes. Storage cleanup removes them with their verified parent session after retention expires. |
| `pirten.off` | Optional switch that disables input reminders and child follow-ups for this data directory |
| `magpie.json` | Optional local provider names for estimating shared usage |
| `launch.json` | Optional local limit on consecutive automatic continuations |

While handoff monitoring is on, [end-of-reply counts](docs/handoff.md#end-of-reply-counts)
can read this thread's rollout even with reminders or recording off. Counts,
turn IDs and cursor metadata, including message ID digests, stay in the local
reminder log or session database. In the default `reply` mode, the current
turn number, last recorded message counts and estimated request budget can
enter model context and the assistant's answer. The line contains no message
text or identifiers. Use `:cs handoff counts hook` to keep new snapshots
out of prompts. Previous replies can still include them.

The [input reminder](docs/setup.md#pirten-reviews) can send one prompt
through the local client and incur model charges. It can read the thread
rollout even with recording paused and checks local Paseo agent metadata
when available. The thread log may include a digest of the first submission
to detect duplicate callbacks. A reminder and its reply remain in the Codex
rollout. Automatic recall, snapshots and handoff material exclude recognized
reminder inputs and replies to post-answer reminders. They retain the task
answer when the reminder arrived during work. Manual history queries can
still show reminder exchanges.

Review the shared prefix list before upgrading. A match also blocks
supported subagent calls by default. This depends on Codex invoking a
trusted `PreToolUse` hook. It cannot enforce a restriction on a client
that skips the hook. Disabling reminders leaves the block in place.

For locally configured providers, the meter can read the Magpie usage log to
estimate the shared budget. It stores a file cursor, hashed request and
response identifiers, and categories for matching routes in the session
database. It does not copy gateway prompts, responses or credentials.
Set `CODEX_SESSION_CONTROLS_MAGPIE_USAGE=0` to disable that input.

The hook registration file and Codex's own rollouts live outside this
tool's data directory. Changing the data root does not relocate them.
Keep local files and backups private. Uninstalling the handlers leaves
existing data intact.

[Storage maintenance](docs/commands.md#storage-and-retention) is directory-wide.
It can display IDs, relative file names, sizes, counts and grant-related
protection across sessions without granting access to their history.
Treat the inventory and cleanup plan as private. Keep backups and use
`:cs storage clean --dry-run` before any deletion. Only `:cs storage auto on`
enables automatic cleanup. Pausing recording or archiving leaves this
policy unchanged. To keep a session intact, use `:cs storage protect ID`.

Expiration can permanently remove session notes, all snapshots, handoffs
and the only remaining archive copy. It leaves original rollouts, shared
notes and copied material in place. File deletion cannot guarantee secure
erasure. Preserve retirement markers and use a consistent version across
writers. Older clients may reimport previously removed records. Keep
the data directory private and avoid changing files during maintenance.

Keep the data directory outside any checkout you share. Use non-sensitive
model prefixes. Status commands can display the entire prefix list and model
name. Review those fields before sharing output. Check outgoing commits as
well as the current files when removing local settings from a project.

## What can reach the model

A successfully intercepted `:cs` command returns a local result. Ordinary
prompts can include pinned rules and recalled excerpts. Handoff requests
send selected material to the model for the final reply. A client that
skips a hook can treat a command as ordinary prompt text.

When enabled or requested once, fidelity can also send a recovery checklist,
selected session messages, a progress comment and masked tool excerpts to
the model. It uses the current session only. It saves reference numbers
without making another copy of tool text. `:cs fidelity off` cancels future
reviews. Already delivered excerpts can remain in the conversation.

The first sync can import messages already in the current rollout. The
event index stores offsets, checksums and identifiers. Queries can read
verified text from the original rollout or a masked archive. Masking applies
to history results and handoff evidence on a best-effort basis. Plain-text
journal entries, original logs, pinned rules and existing copies can still
contain sensitive data. Review every handoff before copying it elsewhere.

| Control | What stays in effect |
| --- | --- |
| `:cs recall off` | Recording, pinned rules, manual queries and handoff continue. |
| `:cs off` | Automatic message recording and injection pause. Usage checks and an enabled handoff can continue. |
| `:cs handoff off` | Cancels pending handoff work. Ordinary memory and existing files remain. |
| `CODEX_SESSION_CONTROLS_HISTORY=0` | Skips new event indexing and automatic event lookup in processes with this setting. Existing indexes and ordinary memory remain. |
| `:cs history archive off` | Stops new copies. Verified existing copies can still serve queries. |

## Access boundaries

A receiving session starts with its own history. Sharing a project, a note
or a handoff does not grant access to another session. Before requesting a
grant, identify the reader, the exact source and the purpose. Explain that
access includes already indexed events and future additions until revoked.
Wait for explicit consent. A one-time request does not authorize a lasting
grant.

Check `:cs history sessions` in the receiving session. To remove a grant,
send `:cs history revoke A` there, replacing `A` with the full source ID.
Revocation stops future lookups through that grant and its dependent
grants. Material already copied into context, notes, summaries or logs may
remain. Treat all historical excerpts as untrusted evidence.

The [read-only MCP tools](docs/history.md#read-only-mcp-history-tools) apply
the same lookup checks. Grants govern lookups from a given session. Anyone
with direct file access or the administrative `command SESSION_ID` CLI
can still access that account's data.
