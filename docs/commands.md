# Command reference

[Home](../README.md) · [中文首页](../README.zh-CN.md) · [Setup](setup.md) · [Handoff](handoff.md) · [History](history.md)

Send **one command per Codex prompt**. The hook handles commands starting
with `:cs`. Use the colon form because clients can intercept slash commands
before they reach the hook. The examples use the current source tree.
For terminal equivalents, see [terminal access](setup.md#terminal-access).

## Inspect the session

| Command | Result |
| --- | --- |
| `:cs` or `:cs status` | Session ID, snapshot policy, recall mode, scope, fidelity, archive, handoff and pinned rules |
| `:cs help` | Commands available in the running version |
| `:cs doctor` | Registration, observed hooks, last failure, transcript availability, search backend and data directory |
| `:cs recall stats` | Recorded messages, snapshots, recall queries and deliveries |
| `:cs recall last` | References delivered by the last successful recall |
| `:cs history stats` | Indexed events, coverage and unavailable, truncated or unpaired records |
| `:cs history sessions` | Current reader and authorized history sources |
| `:cs handoff status` | Effective policy, model, limits, usage, [last reported message counts](handoff.md#end-of-reply-counts), attempts, trigger and recovery paths when present |
| `:cs pirten status` | Shared model prefixes, reminder policy, delegation block and observed counts |
| `:cs benchmark` | Offline retrieval benchmark using temporary synthetic sessions |

A **turn** is a completed assistant turn when its ID is available. A **model
request** is an estimate from usage records. A turn can involve several
requests. A **delivery** counts a prompt that received recalled items. An
**event** can be a message, tool call or tool result. These counters measure
different things.

## Snapshots and recording

| Command | Effect |
| --- | --- |
| `:cs hybrid 75 80 keep 20` | Take a snapshot after 75 assistant replies or at 80% context usage. This is the built-in default. |
| `:cs replies 75 keep 20` | Use the reply threshold. |
| `:cs context 80` | Use the context threshold. |
| `:cs off` or `:cs native` | Pause local message recording, automatic snapshots and context injection. |
| `:cs on` | Switch to reply-count mode with the current thresholds. Use `hybrid` to restore both triggers. |
| `:cs snapshot` | Save a manual checkpoint. |
| `:cs snapshot list` | List the last 20 checkpoints with their IDs and message boundaries. |
| `:cs restore 1` | Queue a nonempty snapshot for a later prompt. Recording and recall must be active. |

Use the ID returned by `snapshot list` in place of `1`. Snapshots reference
the goal, latest request, progress, decisions, constraints and pending work.
The recent window considers up to two messages per requested reply, capped
at 50 messages. Each memory excerpt is limited to 360 characters. Pinned
rules take priority within the [context budget](history.md#natural-language-history-recall).
`keep` controls the snapshot window. It does not purge older records.
Codex chooses when to compact its native context.

On resume, recording skips the paused part of the rollout. If the rollout
is unavailable at resume or replaced, the new file's first sync imports
only messages timestamped after resume. Handoff can still monitor usage
while recording is paused. Use `:cs handoff off` to disable that separately.

## Input reminders and subagents

The `pirten` commands use the shared [model prefix list](handoff.md#automatic-mode).
It starts empty. For example, use `:cs default handoff model-prefix demo`
for future sessions or `:cs handoff config model-prefix demo` for this one.
The calling model must match even with `:cs pirten on`.

After the first progress update, tool call or direct answer, the client can
send one reminder, “注意依照指令推进，有不明白的地方请询问用户”. A second user input
prevents it. Further progress and repeated callbacks cannot trigger another prompt.
Handoff and the shared request cutoff take priority.

| Command | Effect |
| --- | --- |
| `:cs pirten status` | Show the shared prefix, reminder policy, delegation block and counts. |
| `:cs pirten logs` | Show counts, action and outcome for each recent attempt. |
| `:cs pirten on` or `:cs pirten auto` | Allow the reminder on matching models. |
| `:cs pirten off` | Disable reminders and child follow-ups in this session. |
| `:cs pirten config max 4` | Lower the per-thread attempt ceiling. Valid range 0–16. |
| `:cs pirten config block-subagents on` | Block delegation on matching models (default). |
| `:cs pirten config block-subagents off` | Allow normal subagent use. |
| `:cs pirten config subagents on` or `off` | Control child follow-ups when delegation is allowed. |
| `:cs default pirten auto` or `on` or `off` | Set the reminder mode for new sessions. |
| `:cs default pirten max 4` | Set the attempt ceiling for new sessions. |
| `:cs default pirten block-subagents on` or `off` | Set the delegation block for new sessions. |
| `:cs default pirten subagents on` or `off` | Set the child follow-up preference for new sessions. |

Disabling reminders leaves the block in place. To allow subagents without
child follow-ups, turn `subagents` off and then `block-subagents` off.
The evidence check defaults to `0`. See [limits and logs](setup.md#limits-and-logs).

## Fidelity after compaction

Fidelity starts off and applies to the current session. It requires active
recording and recall. It works independently of handoff and archive settings.

| Command | Effect |
| --- | --- |
| `:cs fidelity on` | Ask the agent to review the task on each `SessionStart` with source `compact`. |
| `:cs fidelity status` | Show the automatic switch, a queued review and any recording or recall pause. |
| `:cs fidelity recover` | Queue one review for the next eligible ordinary prompt. The switch stays unchanged. |
| `:cs fidelity off` | Disable automatic reviews and cancel any queued review. |

If the task has already been compacted, send `:cs fidelity recover` on its
own, then send a prompt such as “Continue the migration and check the last
failed test.” Repeated requests share one queue entry. An automatic review
can also satisfy it. A plain resume keeps normal snapshot behavior. A
queued snapshot restore has priority on an ordinary prompt. Recovery waits
during a queued or requested handoff and when there is too little space.
Pausing recording or recall cancels the queue and suspends automatic reviews.
`:cs reset` turns fidelity off.

The hook uses the existing snapshot, including the original goal, most recent
request, decisions, constraints and pending work. It also tracks message
numbers for likely user corrections, decisions and test reports. These
matches are heuristics. The recovery checklist asks the agent to check gaps
against the current session's history and respect newer user instructions.
A client must deliver the hook output, and follow-up queries depend on the
model and available tools.

The hook checks up to 16 recent tool results, up to three retained result
references and the latest progress comment. It skips unpaired tools, history
query echoes and individual event records over 128 KiB. Up to four verified
history excerpts can accompany snapshot excerpts. The same [context budget](history.md#natural-language-history-recall)
applies, with pinned rules first. Only the current session is considered,
even with history grants. `CODEX_SESSION_CONTROLS_HISTORY=0` leaves only the
journal review. The mode stores reference numbers and uses the existing
history verification and masking rules. Older events may require a targeted
lookup. A matching command or nearby edit alone does not establish success.
Use `:cs recall last` for delivered references and `:cs history stats` to
inspect index coverage.

## Recall, notes and scope

| Command | Effect |
| --- | --- |
| `:cs recall auto` | Automatically retrieve up to three matches. |
| `:cs recall deep` | Raise the limit to eight. |
| `:cs recall passive` | Retrieve on recognized retrospective or continuation prompts. |
| `:cs recall off` | Pause automatic recall. Recording, pinned rules and manual queries remain available. |
| `:cs recall on` | Re-enable the selected recall mode. |
| `:cs memory set db Use PostgreSQL for integration tests` | Save a note under `db` in the selected scope. |
| `:cs memory list` | List recent entries in the selected store. |
| `:cs memory search PostgreSQL` | Search the selected store. |
| `:cs memory show 1` | Inspect a complete memory entry by ID. This can include plain text. |
| `:cs memory forget 1` | Remove that entry from local retrieval and restoration. Check the scope and ID first. |

To share a deliberate note across sessions in one project, send the following
commands separately. Select `project` in the receiving session too.

```text
:cs scope project
:cs memory set test_command python3 -B -m unittest discover -s tests
:cs memory search test_command
:cs scope session
```

`session` is the default. `project` uses the nearest Git working tree or
the working directory. `:cs scope global` shares saved notes across projects.
Only explicitly saved notes go into shared stores. The chosen scope changes
which store `memory` commands address. It never grants access to another
session's history.

Each `memory set` creates a revision, even when restoring a previous value.
Different keys can share text. Forgetting an entry leaves Codex's own
transcript intact. Memory IDs, history event IDs, snapshot IDs and rule IDs
are separate. See [history queries](history.md) to inspect a tool call.

## Pinned rules and defaults

| Command | Effect |
| --- | --- |
| `:cs rule add Explain changes in Chinese` | Pin a session preference. Up to ten rules are allowed. |
| `:cs rule list` | List rule IDs and full text. |
| `:cs rule edit 1 Run tests before committing` | Replace the text of the selected rule. |
| `:cs rule remove 1` | Remove one rule. |
| `:cs rule clear` | Remove all pinned rules for this session. |
| `:cs default` | Show defaults for new sessions. |
| `:cs default replies 100 keep 30` | Set the default snapshot policy. |
| `:cs default recall passive` | Set the default recall mode. |
| `:cs default handoff model-prefix demo-` | Set one case-sensitive model prefix for new sessions in automatic mode. |
| `:cs default handoff model-prefix demo-,Lab/` | Replace the defaults for new sessions. Either prefix enables monitoring. |
| `:cs default handoff model-prefix ""` | Clear all default prefixes. New sessions start with automatic handoff off. |
| `:cs default reset` | Restore built-in snapshot, recall, archive, handoff and reminder defaults. |
| `:cs reset` | Apply defaults to this session, return to session scope and clear pinned rules. |

The first regular hook saves the session settings. Changing defaults leaves
existing sessions alone. To restart only the handoff period, read about
[handoff reset](handoff.md#reset-and-retention) first.

## Starting sessions

| Command | Effect |
| --- | --- |
| `:cs new` | Open an independent blank session in the same workspace. |
| `:cs new TASK` | Create a session and immediately submit TASK. |
| `:cs handoff launch` | Submit this cycle's validated final handoff once. |
| `:cs handoff auto-launch auto` | After a verified delivery, use this session's model prefix list to decide whether to launch. |
| `:cs handoff auto-launch on` or `off` | Always launch on delivery, or leave it manual. The initial setting is `off`. |
| `:cs launch mode auto` | Prefer Paseo and use native Codex if unavailable before creation. |
| `:cs launch mode paseo` or `native` | Require that backend. |
| `:cs launch status` | Show policy, depth and the latest manual and handoff launch results. |
| `:cs launch check` | Check the local Paseo binding, Codex executable and inherited settings without creating a session. |
| `:cs default handoff auto-launch auto` | Set the launch rule for new sessions. Also accepts `on` and `off`. |
| `:cs default launch mode auto` | Set the backend for new sessions. Also accepts `paseo` and `native`. |

Read [launch requirements and outcomes](handoff.md#start-a-new-session) before enabling automation.

## Handoff and maintenance

| Command | Effect |
| --- | --- |
| `:cs handoff on` | Enable handoff manually and initialize a new attempt cycle. |
| `:cs handoff off` | Disable handoff manually and cancel queued or requested work. |
| `:cs handoff auto` | Remove a manual override and check the current model against this session's list. |
| `:cs handoff counts reply` | Show the [current turn and last message counts](handoff.md#end-of-reply-counts). Tool completions refresh the request estimate. Stop reports the remaining budget. This is the default. |
| `:cs handoff counts hook` | Only use the Stop notification. The client controls its visibility. |
| `:cs default handoff counts reply` or `hook` | Set the display mode for future sessions. |
| `:cs handoff config model-prefix demo-` | Set one [model prefix](handoff.md#automatic-mode) for this session. Manual overrides stay in effect. |
| `:cs handoff config model-prefix demo-,Lab/` | Replace this session's list. Separate prefixes with commas and no spaces. Any prefix can match. |
| `:cs handoff config model-prefix ""` | Clear the list for this session. In automatic mode, no model will match. |
| `:cs handoff now` | Request a one-time handoff after the next normal reply. |
| `:cs handoff show` | Recover a copyable summary or preview the current evidence. |
| `:cs handoff config turn 90 reserve-turns 1` | Change only the named settings. See [all thresholds](handoff.md#budgets). |
| `:cs handoff config attempts 3` | Allow up to three model requests for one handoff, including the first. Set to 1 to disable [retries](handoff.md#validation-and-retries). |
| `:cs default handoff attempts 3` | Set the attempt limit for future sessions. Existing sessions keep their limit. |
| `:cs handoff reset` | Cancel pending work and start a new evidence period. |
| `:cs update --check` | Fetch from `origin` to check for updates. |
| `:cs update` | [Fast-forward a clean Git checkout](setup.md#updates-and-removal). |

See the [history guide](history.md) for `ask`, `search`, `show`, `range`,
file and tool queries, grants, revocation, archive operations and MCP.

## Storage and retention

Storage covers **all sessions in one [plugin data directory](../SECURITY.md#local-files)**.
Automatic cleanup is off until you enable it. The first three commands below
and the preview return JSON without writing files. From a terminal, use
`codex-session-controls current storage clean --dry-run` for the preview.

| Command | Effect |
| --- | --- |
| `:cs storage status` | Total file bytes, archive bytes, overages, session counts, policy and last automatic run if available |
| `:cs storage list` | Session IDs by decreasing size, end times, `recent` and `protected_by` reasons |
| `:cs storage inspect ID` | Relative filenames, sizes, counts and SQLite free page bytes for one ID |
| `:cs storage clean --dry-run` | Preview per-session actions and estimated space savings |
| `:cs storage protect ID` | Exclude a session from trimming, expiration and optimization |
| `:cs storage unprotect ID` | Remove only the manual protection for that session |
| `:cs storage config days 120 keep 40` | Change the named fields for the whole directory |
| `:cs storage clean` | Recalculate and apply the plan immediately, including irreversible deletions |
| `:cs storage optimize` | Run SQLite `VACUUM` on eligible databases without trimming or expiring records |
| `:cs storage auto on` or `:cs storage auto off` | Enable or disable future cleanup on `SessionEnd` |

Replace `ID` with a full session ID. Check the preview before enabling
automatic cleanup or running `clean`. A preview reserves nothing. A later
run sees new activity, grants, files and configuration. Manual cleanup works
with automatic cleanup off. Neither `:cs off` nor `:cs reset` changes this
directory-wide policy.

### Read a cleanup plan

- **`expire: "age"`** removes an old session without an archive. Both age and
  recent-session limits must allow it. This can happen even under budget.
- **`expire: "archive_budget"`** removes the entire eligible session and its
  archive together. This requires the same age and recent-session checks
  plus an excess of verified archive files. It applies even when new
  [archive copies](history.md#optional-archives) are disabled.
- **`expire: null`** keeps the session. The plan may still trim old automatic
  snapshots, remove older handoff versions or compact SQLite files.
  `snapshots` counts individual trims. Expiring a database deletes **all**
  its snapshots even when this field is zero.

Expiration removes the local journal, session notes, event index, all
snapshots, handoff drafts, final handoff and recognized versions, and any
associated archive including retained copies and tombstones. It keeps
settings, pinned rules, diagnostics and a small `.retired` file. Codex
rollouts, shared notes, defaults and the grants catalog remain in place.
There is no undo. Keep backups of material you need.

### Retention settings

`config` accepts one or more field and value pairs. Values are integers from
1 through 2147483647. Unspecified fields keep their values.

| Field | Default | Applies to |
| --- | ---: | --- |
| `days` | 90 | Minimum age since a confirmed end, in 24-hour periods |
| `keep` | 30 | Most recently ended sessions exempt from whole-session expiration |
| `snapshots` | 20 | Newest checkpoints kept per retained session |
| `versions` | 5 | Newest historical handoff files kept per retained session, by modification time |
| `max-mib` | 1024 | Soft budget for all regular files under the data directory |
| `archive-mib` | 256 | Separate soft budget for archives, oldest eligible sessions first |

Manual, pre-compaction and final handoff checkpoints, plus the referenced
handoff snapshot, survive trimming even outside the newest window. A manual
checkpoint can reuse the previous snapshot ID at the same message boundary.
The latest handoff and draft stay separate from historical versions.

The current session, sessions without a reliable end, manual protections,
all participants in history grants, pending recoveries and handoffs are
excluded from maintenance. A new local note, manual snapshot or CLI sync
after an end also keeps the session active until another end. A missing
or unsafe index, an unverifiable archive or a busy database can prevent
maintenance. A damaged policy or grant catalog stops the run.

One MiB is 1,048,576 bytes. Overages can trigger compaction of databases
with free pages. Only `managed_archive_bytes` can trigger archive expiration.
Unverified files can contribute to reported usage. Neither budget overrides
protection or guarantees a limit. `VACUUM` can temporarily need extra disk
space. After a run, check `failures`, each action's `result`, `reclaimed_bytes`
and remaining overages. A result of `incomplete` can mean some files already
changed. Review a fresh preview before retrying.

### Automatic runs and reopening sessions

After a successful `SessionEnd`, the hook releases the ending session's lock
and checks whether a run is due. It skips that session. Automatic cleanup
runs at most once per 24 hours and requires a client that sends this event.
There is no background service. In `storage status`, `policy.last_run`
records the start of the attempt in Unix seconds. The hook records it
before deleting anything. `last_reclaimed_bytes` and `last_failures` appear
when the attempt finishes. Check `:cs doctor` if these fields remain missing.

Cleanup, optimization and enabling automatic runs require POSIX file locks
and directory descriptors. Use the same version for the CLI and all hooks.
Old sessions lacking end information stay protected. Keep the retirement
marker with the settings. It preserves retired ID ranges, a time boundary
and an available cursor fingerprint without saving event text or log paths.
On reopening or replacing the log, the plugin skips a matching retired
prefix. Other pre-existing entries need a valid timestamp after retirement
and no later than the current time. Undated live appends can be recorded.
Older releases do not honor the
marker and can reimport history. See [local file handling](../SECURITY.md#local-files).
