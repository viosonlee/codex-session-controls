# Session handoff

[Home](../README.md) · [中文首页](../README.zh-CN.md) · [Commands](commands.md) · [History access](history.md#authorizing-a-handoff)

A handoff is a copyable `SESSION_HANDOFF` message for continuing a task in a
fresh conversation. By default you decide where to paste it. Optional
launches can send it directly. Neither route grants access to history.

## Try a one-time handoff

1. Send `:cs handoff status`. Check the current state before changing it.
2. Use `:cs handoff now` to queue a handoff. This works even when automatic
   handoff is off. It preserves the automatic switch.
3. Send a normal prompt, for example, “Finish the current check and report
   what remains.” At the reply boundary the hook requests a handoff.
4. Use `:cs handoff show` to retrieve the complete copy. The raw reply
   can still show `[CS_RECALL]` where the hook inserts the Recall section.
   Review the completed text for accuracy and sensitive information. Paste it in the new
   conversation and tell Codex what to do next.

## Start a new session

Send `:cs launch check` to inspect availability without sending a task.
`:cs new` creates an empty session. Add a task to start work immediately.
`:cs handoff launch` requires a saved, validated final for this cycle. It
rechecks the file and sends only the masked final with a continuation
instruction. Drafts, evidence JSON and fallback previews stay local.

### Enable automatic continuation

First send `:cs launch check` and `:cs handoff status` separately. Check the
model name and existing prefixes. The following example enables handoff and
automatic launch for a model such as `demo-large` in the current session.
Replace `demo-` with your own prefix. Setting a list replaces the old list
and also affects [reminders and delegation](setup.md#pirten-reviews).
Send one line at a time.

```text
:cs handoff config model-prefix demo-
:cs handoff auto
:cs handoff auto-launch auto
:cs handoff status
```

Look for `handoff: on`, `automatic match: yes` and
`auto-launch: auto (effective: on)`. The handoff triggers at the first
[usage cutoff](#budgets). Once the final passes validation, the new
session receives the continuation instruction and the masked text.
Sending a prompt can incur charges. Both sessions share the working
directory, so avoid continuing the same edits in the source.

For subsequent sessions to continue the chain, give new sessions both rules.
These defaults apply to **all future sessions** sharing this data directory.

```text
:cs default handoff model-prefix demo-
:cs default handoff auto-launch auto
:cs default
```

Use `:cs handoff auto-launch off` here or `:cs default handoff auto-launch off`
for future sessions to keep handoff summaries and stop automatic launches.

The built-in automatic launch setting is `off`, including on upgrade.
`:cs handoff auto-launch auto` uses the same case-sensitive model prefix
list as automatic handoff. `on` accepts any model. Both apply when a new
final is saved, including a one-time `:cs handoff now` request. Neither
changes the handoff thresholds or replays a previous delivery. Use
`:cs default handoff auto-launch auto` to apply the matching rule to future sessions.

The default limit is three consecutive automatic continuations. To change
the limit for existing and future sessions on this machine, set
`{"max_auto_depth": 10}` in `launch.json` in the local data directory
(normally `~/.codex/session-controls/`). Use an integer from 1 to 10.
A missing or invalid setting uses the default. Check the current count
and limit with `:cs launch status`. At the limit, review the next handoff
and use `:cs handoff launch` to continue manually.

### Choose a backend

The default `:cs launch mode auto` uses these backends in order.

1. Local Paseo needs Node.js and a Paseo CLI installation with
   `@getpaseo/client`, `ws`, a local owner socket and caller-selected agent IDs.
   The adapter checks the source thread, workspace, directory and daemon.
   It submits the first prompt with the creation request. Once the daemon
   accepts it, startup can finish even if the local 45-second wait expires. A new
   independent agent appears in that workspace. The client decides which
   tab has focus. The target ID is a Paseo agent ID.
2. Native Codex runs a prompt in a detached `codex exec --json` process.
   Check `:cs launch status` for the Codex thread ID and use
   `codex resume THREAD_ID` after the run. Background turns cannot prompt
   for interactive approvals. A blank launch opens the Codex TUI in tmux,
   GNOME Terminal, Xfce Terminal, Konsole or xterm. Without a compatible
   terminal the result is `no_terminal`.

Both use the same working directory. A live model or effort takes priority,
then the bound Paseo settings and local turn context. An unavailable value
uses the client default. Sensitive masked model names cannot be forwarded.
Native tasks use the recorded read-only or workspace-write sandbox, falling
back to read-only. Select `:cs launch mode paseo` or `:cs launch mode native`
to require one backend. Prefix the command with `default` after `:cs` to
set the backend for future sessions.

Check `:cs launch status` after a launch. For Paseo, `created` means a blank
agent was created. `sent` means Paseo confirmed the first prompt started.
If creation succeeds without that confirmation, the result is
`delivery_unknown`. Native `queued`
and `terminal_requested` only confirm the launch request. Native background
work can progress to `running`, `completed` or `failed`. A blocked binding,
an uncertain creation or an unconfirmed first message never causes a second
backend to run. If you see `unknown`, `delivery_unknown` or a stuck `starting`,
check the target and request IDs before doing more work. Repeating
`:cs handoff launch` returns the recorded result for that delivery unless
creation was ruled out. You can still recover the text with `:cs handoff show`.

## Diagnose a stalled handoff

Run `:cs handoff status` in the source session, then `:cs launch status`.
The first tells you whether a final was saved. The second reports the
most recent launch and its target or request ID. Check that it belongs to
the current handoff before acting.

| Observation | What to do |
| --- | --- |
| `idle` with a value for `pending tokens` | The hook saw the cutoff. Check `last hook`. A tool completion can ask the model to wrap up, but an interrupted request may never reach Stop. Check `draft` and review `:cs handoff show` if work has stopped. |
| `requested` or `manual_required` | Inspect `attempts`, `max attempts` and the retry reason or error. Let a pending attempt finish. For manual recovery, review the text from `:cs handoff show` before copying it. |
| `delivered` without a launch for this handoff | Check the effective automatic launch switch, the model prefix and the depth limit. If the task still needs a new session and none started, send `:cs handoff launch` once. |
| Paseo shows an empty session | `created` is expected for a blank `:cs new`. For a prompted launch, check the target for its first message or progress. With `unknown`, `delivery_unknown` or `starting`, wait and verify the target before manually sending anything. |
| The chain stops after one session | Check `:cs handoff status` in the receiving session. Its model must match its own rules in automatic mode. Check the defaults and the depth limit. |

## Read the state

The effective switch and the progress of a handoff are separate fields in
`:cs handoff status`. For example, `handoff: on` with `state: idle` means
monitoring is active and no handoff has been requested yet.

| State | Meaning | Next step |
| --- | --- | --- |
| `idle` | No request in progress | Continue working or inspect a preview with `:cs handoff show`. |
| `armed` | A one-time request is queued | Finish the next normal reply. |
| `requested` | The hook has requested a final message | Let the response finish. A retry uses the same saved evidence. |
| `delivered` | The final message passed validation and was saved | Review the output before sharing it. |
| `manual_required` or `failed` | The automatic cycle stopped | Check the error, use `:cs handoff show` and inspect the draft when available. |

## Automatic mode

New sessions start in `auto` mode with an empty list. Monitoring turns on
when the model name starts with **any** configured prefix. The match is
case-sensitive and independent of the provider. A match enables monitoring.
The [budgets](#budgets) determine when the hook requests a handoff.

The same list selects the [input reminder and subagent block](setup.md#pirten-reviews).
A manual handoff override changes only the handoff switch. A pending handoff
or a shared request estimate at the cutoff suppresses reminders.

| Scope | One prefix | Multiple prefixes | Clear all |
| --- | --- | --- | --- |
| This session | `:cs handoff config model-prefix demo-` | `:cs handoff config model-prefix demo-,Lab/` | `:cs handoff config model-prefix ""` |
| New sessions | `:cs default handoff model-prefix demo-` | `:cs default handoff model-prefix demo-,Lab/` | `:cs default handoff model-prefix ""` |

For example, `demo-,Lab/` matches `demo-large` and `Lab/small` and leaves
`Demo-large` and `other/demo-large` off. Each command replaces the whole
list. Separate printable prefixes with commas and no whitespace. Duplicates
are removed. An empty entry such as `demo-,,Lab/` rejects the entire change.
Use `""` alone to clear the list. Prefixes are stored in plain text and appear
in status output. Keep sensitive values out of them.

To switch a manually enabled session to two prefixes, send each line separately.

```text
:cs handoff config model-prefix demo-,Lab/
:cs handoff auto
:cs handoff status
```

Check for `handoff mode: auto` and `model prefix: demo-,Lab/`. A matching
model reports `automatic match: yes`. Check `handoff` for the effective switch.

- **This session.** In automatic mode, changing the list checks the model
  immediately. Manual `:cs handoff on` and `:cs handoff off` stay in effect
  until `:cs handoff auto` clears the override. Check `:cs handoff status`
  for the effective switch, mode, prefixes, model and match.
- **New sessions.** Setting or clearing the default list selects automatic
  mode for future sessions. Check `:cs default` to see the rule. Saved sessions
  keep their settings. Older sessions with a manual switch keep that switch.
  A previously saved single prefix remains one literal prefix. If you used
  a development version with a built-in prefix, configure your own list.
- **Model changes.** The hook prefers the event's `model`. When it is missing,
  the hook checks new local `turn_context` records and uses the last known
  model while its cache is valid. A new session with an unknown model starts
  off. A queued or requested handoff can finish before a rule change takes
  effect. Changing the model or list never restarts a completed or failed
  handoff.

Manual `on` starts a new attempt cycle. Manual `off` cancels an armed or
requested handoff. Check status first. Repeating `on` while a handoff is
underway can discard its pending state.

## End-of-reply counts

With monitoring on, `:cs handoff counts reply` is the default. The
[Codex UserPromptSubmit hook](https://learn.chatgpt.com/docs/hooks) supplies
a short line for Codex to copy at the end of an ordinary main-thread answer.
This uses a little context and makes no extra model request. The line can
appear in clients that display only the assistant's answer.

> 会话统计｜第 4 轮｜上次回复结束时：用户输入 3 条，正式回复 3 条，进度 5 条｜本轮最近工具完成时：累计请求估算 72/90

- The turn number includes the current turn. Extra inputs in that turn
  keep the same number. A handoff reset leaves the session total intact.
- The initial line uses the last completed Stop. During a tool-heavy turn,
  `PostToolUse` updates the cumulative request estimate and cutoff when they
  change. The line labels this new observation separately and keeps the
  previous message counts. Duplicate callbacks leave the line unchanged.
  Each update uses a little context. The denominator is the local handoff
  cutoff. Generating the final answer can consume another request.
- Codex is asked to skip the line for strict formats, handoffs, progress
  messages and deliverables. It can omit or change the line. The hook skips
  the hint when recording is paused, a handoff is due, or rules and recall
  leave insufficient context. Use `:cs handoff counts hook` for automation
  that requires unchanged answers. Prefix either command with `default`
  after `:cs` to set the mode for future sessions.

At Stop, the hook refreshes usage to include requests made during the turn.
When the answer contains the exact counts line, clients that display
`systemMessage` receive a separate budget update if usage is available.

> 本次回复结束时｜请求估算 73/90，距交接线还剩 17 次

If the line is missing, the notification also includes the completed message
counts. Clients that hide notifications can use `:cs handoff status` to see
`last stop requests` alongside the current usage.

The [input reminder](setup.md#sending-one-reminder) uses the same counts.
A confirmed reminder counts as a user input and is marked as such. The Stop
report waits for the answer to that input. An active handoff takes priority.
Duplicate callbacks, interrupted turns, child stops and incomplete or
unverifiable transcripts do not produce a new Stop report.

## Budgets

The first limit reached can trigger a request. Default cutoffs are the
thresholds minus their reserves. The token calculation also uses the
smaller of the configured threshold and the reported model window.

| Measure | Threshold | Reserve | Usual trigger |
| --- | ---: | ---: | ---: |
| Context tokens | 250,000 | 12,000 | 238,000 |
| Completed turns | 90 | 1 | 89 |
| Estimated model requests | 100 | 10 | 90 |

For example, a context window of 200,000 tokens brings the token trigger
down to 188,000 with the default reserve. The minimum token cutoff is one.
If a turn ID is unavailable, status can show a fallback estimate from
assistant messages. Missing usage is reported as `unknown`.

Send each line separately. These examples set the built-in values.

```text
:cs handoff config token 250000 turn 90 reserve-tokens 12000 reserve-turns 1 attempts 3
:cs handoff config request 100 reserve-requests 10
```

Thresholds and attempts are positive integers. Each reserve can be zero
and must be smaller than its threshold. The command checks the proposed
values together with unchanged settings before saving. For example,
`:cs handoff config turn 90` updates only the turn threshold. It preserves
the current mode and turn count. Lowering a cutoff below current usage can
cause a request on the next eligible `Stop`.

### How usage is counted

Magpie accounting is optional. To enable it, create `magpie.json` in the
local data directory shown by `:cs doctor`. List the exact provider names
that share one allowance. For example, replace both sample names below
with names from your gateway.

```json
{"providers": ["demo-east", "demo-west"]}
```

This list is independent of model prefixes. A qualified model must have
one of these names before the slash. For an unqualified model the hook
checks the provider field. A missing, invalid or empty list leaves only
the thread estimate. Changing the group recalculates gateway usage from
the available log. Keep the file outside the source tree.

- For configured providers the meter reads the local usage file at
  `$XDG_CONFIG_HOME/magpie/usage.jsonl` (normally `~/.config/magpie/usage.jsonl`).
  Set `CODEX_SESSION_CONTROLS_MAGPIE_USAGE` to an absolute file path or
  `0` to disable this input. The meter matches the Codex session ID, counts
  each route once and keeps the larger main-thread estimate from the gateway
  and rollout. It adds shared `collab_spawn` requests at any depth and
  client cancellations with upstream HTTP 200. A matching local response
  ID prevents double counting these additions. Guardian approvals are shown
  separately and excluded pending confirmation of provider accounting.
  For example, 74 main requests, 14 child requests and 2 such cancellations
  reach the default cutoff of 90. Only the parent requests the handoff.
  If the file disappears, previously observed routes remain counted.
  Without gateway evidence the original per-thread estimate applies.
- With automatic handoff enabled, `PostToolUse` checks incremental usage during
  long turns. The first token crossing is remembered even when a later sample
  drops below the cutoff in the same batch or after compaction. At the first
  tool completion that sees the crossing, the hook asks the model to stop
  calling tools and wrap up. It also saves a masked recovery draft when
  evidence is available. The next eligible `Stop` refreshes the draft and
  requests a handoff using the latest work. Tool calls do
  not count as completed turns. `handoff status` shows the pending token
  value, latest hook and draft path. Turning handoff off or resetting clears
  the pending crossing. When a unique rollout is available, enabling handoff
  uses its latest usage and skips older peaks. Pausing local recording with
  `:cs off` leaves handoff monitoring active if it was enabled.
- One long turn can involve many model requests. The default request budget
  is 100 with 10 reserved for wrapping up. At 90 estimated requests the next
  tool completion saves a masked recovery draft when evidence is available
  and sends a one-time instruction to finish the current reply. If both
  limits are reached together, one instruction covers both. When the
  latest request has a unique history event, an in-progress draft can cite
  up to three recent tool pairs from that attempt by event number. The next
  eligible `Stop` refreshes the draft and requests the formal handoff. A
  reply that reaches the cutoff without tool use also gets this protection.
  The request, turn and token limits work independently. The first one
  reached can trigger the handoff.
- `:cs handoff status` shows the estimated request count and the distance
  to the local trigger. The meter pairs local response IDs with cumulative
  token totals. A reused ID with a new total counts as another request.
  Unpaired cumulative totals count once, even in mixed logs. Replayed
  samples and identifiable parent-session echoes are excluded. Missing
  evidence is shown as `unknown`.
  Usage before enabling is counted when available. Compaction, re-enabling
  and `:cs handoff reset` do not replenish the provider's session budget.
  After a reset, the request guard waits for a new response to trigger again.
  Local usage records can lag or omit failed requests. The provider may
  count differently, and a client can ignore the wrap-up instruction.
  Increase `reserve-requests` or `reserve-tokens` for more margin. If a continuation fails,
  check the draft path in `:cs handoff status` or use `:cs handoff show`.

## Drafts and recovery

All paths are relative to the [state directory](../SECURITY.md#local-files).

| Path | Contents |
| --- | --- |
| `handoffs/drafts/<session-id>.md` | Latest local recovery draft, if available |
| `handoffs/<session-id>.md` | Validated final handoff |
| `handoffs/history/<session-id>/` | Previous finals replaced by later deliveries |

- When there is work to recover, the first tool check over the cutoff saves
  a masked Markdown draft under `handoffs/drafts/<session-id>.md`. With
  a threshold still pending, the next tool check can replace a missing
  draft without repeating the warning. A queued `:cs handoff now` keeps
  request monitoring active through the next normal reply, including
  when automatic handoff is off. It keeps the manual trigger and leaves
  the automatic setting unchanged. With automatic handoff enabled,
  `PreCompact`, `Interrupt` and `SessionEnd` also
  save a draft below the cutoff. A compact restart can recover a missed
  checkpoint. These events never block the task, consume a model attempt or
  replace a validated handoff. A draft records local evidence and may omit
  unfinished work. Review it before sharing. A forced process kill may skip
  shutdown hooks. The latest draft remains on disk until the next draft
  replaces it, including across a reset.
- Handoff evidence is masked before keyword extraction and export. Masking
  is best effort. The original journal, rules and previously written files
  remain unchanged.
  For older redaction versions, keywords are rebuilt from surviving masked
  messages only. Use `:cs handoff show` for a fresh copy instead of reusing
  an old reply that may contain keywords whose source was trimmed.

### Validation and retries

- The first eligible `Stop` near a limit asks the model to write the summary
  and leave only `[CS_RECALL]` in section 10. The next `Stop` fills that slot
  from the same frozen snapshot, including the session ID, recall settings,
  commands, keywords and history references. This step makes no model request
  and does not append shared notes. A complete older reply can still pass
  validation, including one that uses a Markdown table for recall fields.
- Before saving, the hook checks unique markers, the title, 11 ordered sections,
  three progress subsections, nonempty content and the frozen recall fields.
  Explicit switches, modes, scopes, old session IDs, commands and event
  references must agree with the frozen data. Keyword lists and quoted notes
  cannot supply them. A placeholder in a saved file is never filled on read.
  `:cs handoff show` checks the saved reply against the file's own masked
  evidence and the journal's request identity. This preserves the final
  reply even when the database loses its evidence. If the file is missing,
  outdated, damaged or conflicts with intact frozen data, recovery uses the
  frozen database copy, then the current period's local history.
- `attempts` caps the total requests for one handoff, including the first.
  The built-in default is 3. Existing sessions and saved defaults keep their
  values. Use `:cs handoff config attempts 3` for this session and
  `:cs default handoff attempts 3` for new sessions. Set either to 1 to
  disable retries. With `attempts 3`, a missing or invalid reply can trigger up
  to two more requests using the same frozen evidence. A valid reply ends
  the cycle. Retries require the same turn that requested the handoff. A
  competing active Stop hook cannot start a new request.
  Damaged or stale evidence, prompt overflow and save failures go directly
  to manual recovery.
- If automatic handoff cannot finish, the hook explains why and suggests
  `:cs handoff show`. `:cs handoff status` displays the latest retry reason or
  terminal error, including which Recall check failed. Raw replies and
  filesystem exceptions stay out of the error message. A new request,
  manual enable, reset or successful delivery clears it.
- The complete `Stop` handoff prompt, including reset instructions and JSON,
  is limited to 7,500 UTF-8 bytes. When trimming the model's copy, the tool
  removes duplicate history, shared notes, older messages and keywords
  before highlights.
  If pinned rules, recall settings and essential evidence still cannot fit,
  the hook requests manual recovery with `:cs handoff show` instead of blocking
  or shortening rules. The frozen local evidence is unchanged.

## Reset and retention

- `:cs handoff status` shows both `epoch turns` (turns since the last reset
  against the trigger cutoff, normally 89) and `session turns` (the cumulative
  total). `:cs handoff reset` syncs available history before setting the new
  turn and message baselines. Until there is new work, `:cs handoff show`
  reports an empty period. Previews, manual and automatic handoffs use only
  work recorded since the latest reset, including the first new goal and
  any new decisions or pending work. Turning handoff off and back on preserves
  both baselines. For sessions reset with an older version, run reset once
  after upgrading to establish the message boundary.
- Reset cancels the pending request but keeps messages, snapshots, ordinary
  recall, pinned rules and the previous recovery file. The file is not shown
  again after reset and is replaced on the next successful delivery. Late
  messages with a known prior turn ID or a pre-reset timestamp are excluded
  from handoff evidence. Reset does not clear Codex's own context.
- Handoffs retain readable summaries. Where local evidence maps uniquely
  to indexed events, the Recall section must include the frozen
  `history_refs`, including up to three recent tool pairs from the progress
  reply's turn and attempt. References alone cannot verify an outcome.
  Older handoffs without references remain readable. Handoffs for shared
  notes include commands to select the scope and recall mode. After reset,
  shared notes remain searchable but are not automatically copied into the
  handoff, since they belong to a separate history.
- [Storage cleanup](commands.md#storage-and-retention) can trim older
  handoff versions in retained sessions. Expiring a session removes its
  drafts and final handoff too. Use `:cs storage protect ID` to keep them.

## Natural-language handoff controls (Codex Skill)

Open this checkout in Codex and select [codex-session-handoff](../.agents/skills/codex-session-handoff/SKILL.md)
from `/skills` or invoke it explicitly with a prompt like one of these.

```text
$codex-session-handoff 当前自动交接开启了吗？还剩多少轮？
$codex-session-handoff 恢复按模型名称自动判断是否开启交接。
$codex-session-handoff 开启自动交接，上限设为 20 万 Token、80 轮，预留 15000 Token。
$codex-session-handoff 只请求一次交接，不改变自动开关。
```

The skill previews changes, asks for confirmation unless explicitly waived,
and verifies the result with the current thread's CLI. It does not enable hooks
or change defaults. Without a usable CLI or thread ID, it suggests manual
`:cs` commands. To use it across projects, copy the skill directory into
`~/.agents/skills/` and make `codex-session-controls` available on PATH.
