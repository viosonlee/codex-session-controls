# Command reference

[Home](../README.md) · [中文首页](../README.zh-CN.md) · [Setup](setup.md) · [Handoff](handoff.md) · [History](history.md)

Send **one command per Codex prompt**. The hook handles commands starting
with `:cs`. Use the colon form because clients can intercept slash commands
before they reach the hook. The examples use the current source tree.
For terminal equivalents, see [terminal access](setup.md#terminal-access).

## Inspect the session

| Command | Result |
| --- | --- |
| `:cs` or `:cs status` | Session ID, snapshot policy, recall mode, scope, archive, handoff and pinned rules |
| `:cs help` | Commands available in the running version |
| `:cs doctor` | Registration, observed hooks, last failure, transcript availability, search backend and data directory |
| `:cs recall stats` | Recorded messages, snapshots, recall queries and deliveries |
| `:cs recall last` | References delivered by the last successful recall |
| `:cs history stats` | Indexed events, coverage and unavailable, truncated or unpaired records |
| `:cs history sessions` | Current reader and authorized history sources |
| `:cs handoff status` | Effective policy, model, limits, usage, attempts, trigger and recovery paths when present |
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
| `:cs default reset` | Restore built-in snapshot, recall, archive and handoff defaults. |
| `:cs reset` | Apply defaults to this session, return to session scope and clear pinned rules. |

The first regular hook saves the session settings. Changing defaults leaves
existing sessions alone. To restart only the handoff period, read about
[handoff reset](handoff.md#reset-and-retention) first.

## Handoff and maintenance

| Command | Effect |
| --- | --- |
| `:cs handoff on` | Enable handoff manually and initialize a new attempt cycle. |
| `:cs handoff off` | Disable handoff manually and cancel queued or requested work. |
| `:cs handoff auto` | Remove a manual override and check the current model against this session's list. |
| `:cs handoff config model-prefix demo-` | Set one [model prefix](handoff.md#automatic-mode) for this session. Manual overrides stay in effect. |
| `:cs handoff config model-prefix demo-,Lab/` | Replace this session's list. Separate prefixes with commas and no spaces. Any prefix can match. |
| `:cs handoff config model-prefix ""` | Clear the list for this session. In automatic mode, no model will match. |
| `:cs handoff now` | Request a one-time handoff after the next normal reply. |
| `:cs handoff show` | Recover a copyable summary or preview the current evidence. |
| `:cs handoff config turn 90 reserve-turns 1` | Change only the named settings. See [all thresholds](handoff.md#budgets). |
| `:cs handoff reset` | Cancel pending work and start a new evidence period. |
| `:cs update --check` | Fetch from `origin` to check for updates. |
| `:cs update` | [Fast-forward a clean Git checkout](setup.md#updates-and-removal). |

See the [history guide](history.md) for `ask`, `search`, `show`, `range`,
file and tool queries, grants, revocation, archive operations and MCP.
