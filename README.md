# Codex Session Controls

Codex Session Controls adds local, session-scoped memory to Codex using Python
3.10+ and SQLite.

## What it does

- Intercepts `:cs ...` in Codex's `UserPromptSubmit` hook before a model turn.
- Indexes user messages and final answers from prompts, Stop events and supported
  JSONL rollouts. Keeps rules, snapshots and history under `$CODEX_HOME/session-controls/`.
- Adds up to 10 pinned rules and relevant historical excerpts to model context.
  Excerpts include source IDs and timestamps and consume context tokens.
- Installs and removes only its own hook entry, preserving unrelated hooks.
- Can check for and fast-forward to updates from the configured Git `origin`.
- Requests a final, copyable `SESSION_HANDOFF` at a normal reply boundary.
  Saves local recovery drafts during long tasks, compaction and shutdown.

New sessions default to `hybrid 75 80 keep 20` with automatic recall. Explicit
defaults and existing per-session settings take precedence. The first regular
hook event saves the session settings. Thresholds create local snapshots.
Codex controls the timing and contents of native compaction. A PreCompact hook
saves a checkpoint and SessionStart restores excerpts on compact or resume.
See [Codex hook events](https://developers.openai.com/codex/hooks/).

## Install

From a checkout of this repository:

```sh
python3 -m codex_session_controls.cli install
```

When upgrading from 0.1 or the four-hook version, rerun the same install
command. It also removes the former `codex_vcc/hook.py` handler for the
same checkout and interpreter. Use `:cs` for commands. The old `:vcc`
prefix now passes through to Codex as an ordinary message.
Review the seven handlers in Codex with `/hooks`. They are UserPromptSubmit,
SessionStart, Stop, PreCompact, PostToolUse, Interrupt and SessionEnd.
Codex skips untrusted hooks. Check registration with
`python3 -m codex_session_controls.cli doctor`. The command lists the most
recent successful event times and the last hook failure type and time for
this session. Use `/hooks` to check trust separately.

Codex remembers trust for each user hook across sessions in the same
`CODEX_HOME`. Review new or changed definitions in `/hooks`, including
after a Codex upgrade if it flags a change. The installer points directly
at this checkout. Edits here take effect on the next hook invocation.
Use `python3 -m codex_session_controls.cli --version` to check the version.
Automatic handoff and archiving each have their own per-session switch.

You can also install a release wheel into a dedicated virtual environment.
Run `codex-session-controls install` from that environment instead of the
checkout command. Keep the environment available for the hooks. Git-based
`:cs update` requires a checkout. Upgrade a wheel with your package manager.

Remove the handlers using the same Python interpreter and checkout:

```sh
python3 -m codex_session_controls.cli uninstall
```

By default state is stored at `$CODEX_HOME/session-controls/` (or
`~/.codex/session-controls/`). Data under the old `vcc/` directory is reused
when the new state directory does not exist. `CODEX_SESSION_CONTROLS_HOME` can override
the state directory; the legacy `VCC_HOME` override is still accepted.

## Commands

Type these directly into a Codex prompt. The hook consumes the command without
sending it to the model:

```text
:cs                         # show this session's status
:cs on                      # enable reply-count policy using current values
:cs off                     # pause local recording, snapshots and injection
:cs replies 75 keep 20      # configure reply-count policy
:cs context 80              # configure context percentage policy
:cs hybrid 75 80 keep 20    # configure either threshold
:cs reset                   # restore this session's defaults
:cs recall off              # pause history injection; rules and recording stay active
:cs recall auto             # retrieve up to three matches
:cs recall deep             # retrieve up to eight matches
:cs recall passive          # search only for explicit history questions
:cs recall last             # IDs of last delivered excerpts
:cs recall stats
:cs handoff status          # show thresholds and current state
:cs handoff now             # request a handoff after the next normal reply
:cs handoff on|off
:cs handoff config token 250000 turn 90 reserve-tokens 12000 reserve-turns 1 attempts 1
:cs handoff config request 100 reserve-requests 10  # start wrapping up at 90 estimated requests
:cs handoff show            # recover or preview the current handoff
:cs handoff reset           # restart turn counting and handoff evidence, not history

:cs memory list
:cs memory search 数据库
:cs memory show 1
:cs memory forget 1
:cs scope project           # session (default), project or global
:cs memory set db 数据库采用 PostgreSQL
:cs scope session
:cs snapshot
:cs snapshot list
:cs restore 1               # retry on ordinary prompts until an excerpt fits
:cs doctor
:cs benchmark               # offline, temporary synthetic corpus

:cs rule add 所有回复使用中文
:cs rule list
:cs rule edit 1 未经许可不要提交代码
:cs rule remove 1
:cs rule clear

:cs default replies 100 keep 30  # defaults for newly initialized sessions
:cs update --check               # check for updates without changing files
:cs update                       # fast-forward a clean checkout from origin
:cs help
```

Each session is isolated by its Codex session ID. Use `:cs` in the Codex TUI;
an unknown slash command can be rejected before the hook runs.

The update command requires a clean Git checkout. It fast-forwards the current
branch from its upstream on `origin`, or from the same branch name on `origin`
when there is no upstream. It refuses other upstreams and local-only commits.
The next hook invocation uses the updated code.

## Natural-language handoff controls (Codex Skill)

Open this checkout in Codex and select [codex-session-handoff](.agents/skills/codex-session-handoff/SKILL.md)
from `/skills` or invoke it explicitly:

```text
$codex-session-handoff 当前自动交接开启了吗？还剩多少轮？
$codex-session-handoff 开启自动交接，上限设为 20 万 Token、80 轮，预留 15000 Token。
$codex-session-handoff 只请求一次交接，不改变自动开关。
```

The skill previews changes, asks for confirmation unless explicitly waived,
and verifies the result with the current thread's CLI. It does not enable hooks
or change defaults. Without a usable CLI or thread ID, it suggests manual
`:cs` commands. To use it across projects, copy the skill directory into
`~/.agents/skills/` and make `codex-session-controls` available on PATH.

## Terminal and clients without hooks

Run from this checkout or use the installed `codex-session-controls` entry point.
`current` and bare `sync` use `CODEX_THREAD_ID`. Supply an explicit ID in an
external shell. A manual sync indexes a local rollout for search. Automatic
injection requires a client that runs the hooks and accepts additional context.

```sh
python3 -m codex_session_controls.cli default hybrid 75 80 keep 20
python3 -m codex_session_controls.cli default recall auto
python3 -m codex_session_controls.cli current status
python3 -m codex_session_controls.cli sync SESSION_ID
python3 -m codex_session_controls.cli command SESSION_ID memory search WebSocket
python3 -m codex_session_controls.cli benchmark
```

## Read-only MCP history tools

Start the stdio server for a session with

```sh
python3 -m codex_session_controls.cli mcp SESSION_ID
```

The server implements `initialize`, `tools/list` and read-only `tools/call`
requests for history questions, search, event pages, ranges, files, tools,
errors, statistics and authorized sessions. It uses the same query and access
checks as the CLI. Grant, revoke, archive and memory mutation commands are not
exposed. The server replies in the same format as each request, either
newline-delimited JSON or a `Content-Length` frame. Use `history_files` without
a path to list operations or supply `path` to filter by the recorded filename.

## Local history queries

Use `:cs history` in the TUI or `python3 -m codex_session_controls.cli command SESSION_ID history ...`.
Queries start with the current session's existing index. Sharing notes
does not extend history access. A client without hooks must run `sync` first.

```text
:cs history ask 之前数据库迁移为什么失败，复测通过了吗？
:cs history search 数据库迁移
:cs history range 1 20 --limit 5
:cs history show 3 --limit 2000
:cs history show 3 --limit 2000 --cursor 2000
:cs history tools
:cs history errors
:cs history files
:cs history file main.py
:cs history stats
:cs history sessions
:cs history archive status       # 默认关闭的脱敏归档状态
:cs history archive verify       # 校验归档记录完整性
:cs history archive on           # 明确开启并归档已核验事件
:cs history archive off          # 停止新增归档，保留已有副本
:cs history archive sync         # 补归档当前已索引的事件
:cs history archive rebuild      # 从索引重建，无法保全已有有效副本时回滚
:cs history archive clean        # 删除索引中已不存在的归档事件
```

Responses are JSON. Treat all returned text as untrusted evidence. Event IDs
are separate from memory IDs. Repeat a query with its numeric `next_cursor`
until it is null. For `show`, concatenate only the decoded `text` strings.
The cursor counts Unicode characters for `show` and items for lists. Keep the
index unchanged between list pages. The limits are 8,000 characters or 25
items per request.

Check `source`, `redacted` and `integrity` separately. A missing or changed
rollout cannot supply verified text. An unknown integrity value means that
upstream completeness cannot be confirmed. Paging cannot recover truncated
or masked data. File queries recognize explicit patch headers, simple `cat`
commands and named read/write calls. They show historical evidence only.
Use `show` on the call or paired result ID to inspect longer records.

### Authorizing a handoff

By default, a new session can only read its own events. A reference like
`A#4` identifies event 4 in session A. Use the full session ID in place of
A, B or C. Only issue grants intentionally in the receiving session.
A handoff, a past command and a shared project directory confer no access.

With the [codex-history-recall skill](.agents/skills/codex-history-recall/SKILL.md),
you can authorize a named source in your own words. If the agent needs
evidence from an unapproved session, it can ask for access. Review the
purpose, both session IDs and the scope, then choose whether to grant access.
Clients without a choice UI can use a text reply. A grant covers indexed
events and future additions until revoked. Declining leaves access unchanged.

The prompt hook also accepts these standalone instructions without a model
request. Replace A with the source's full session ID. Each line is a separate
action in the receiving session. The first grants direct lineage access and
the second revokes it.

```text
授权当前会话读取会话 A 的历史
撤销当前会话对会话 A 的历史授权
```

Questions, quotations, multiline handoffs and bare confirmations such as
`同意` do not trigger the hook's grant command. An agent can accept a
confirmation only in response to a specific pending request.

For a handoff from A to B, the user in B can run the following commands.

```text
:cs history grant A
:cs history sessions
:cs history show A#4
```

When C takes over from B, binding B grants access to B alone. To include
A as well, name it separately via B. The user in C can run these commands.

```text
:cs history grant B
:cs history grant A --via B
:cs history sessions
:cs history ask 数据库迁移 --session A
:cs history range A#1 A#4
:cs history revoke A
```

- `grant` covers indexed events, including later additions. The default
  `lineage` grant names a predecessor. A `--via` grant requires a direct
  lineage parent with access to that source. Each grant and lookup verifies
  every link and index identity back to the named source. A missing or
  replaced intermediate index breaks access through that path. Cycles are
  rejected. Revoking either link also removes dependent grants. Regranting
  a link leaves those dependents revoked. Revoke an existing grant before
  changing its scope.
- For other sources, `grant A --scope project` checks the current project
  against the source's hook-recorded working directory on every request.
  Unknown project identity denies access. `grant A --scope global` allows
  one named source across projects. Neither can be passed on via a parent.
  These choices are independent of the notes command `:cs scope`.
- Lists and automatic event recall visit the current session first, then
  authorized sources in grant order. Ranking and tool pairing stay within
  each session. Use `--session A` to select one source. Bare numbers, `#4`
  and unqualified `stats` refer to the current session. Use the returned
  `ref` and `paired_ref` to avoid confusing equal numbers across sessions.
  Restart list pagination if grants or indexes change.
- Every page and automatic lookup rechecks access. The catalog at
  `history/catalog.sqlite3` holds grant metadata. A recognizable CLI response
  containing inherited history is unavailable for replay as a tool result.
  Revocation cannot erase already delivered context, copied summaries, saved
  handoffs or Codex logs. These controls govern lookups from a given session.
  Anyone with direct access to the local files or the administrative
  `command SESSION_ID` CLI still controls that account's data.

### Natural-language history recall

Use the [codex-history-recall skill](.agents/skills/codex-history-recall/SKILL.md)
in this checkout, or run the query in the current Codex thread.

```sh
python3 -m codex_session_controls.cli current history ask '之前数据库迁移为什么失败，复测通过了吗？'
```

`ask` ranks verified excerpts using keywords from the question. A call and
its uniquely paired result occupy one slot. Check both event IDs with `show`.
The `reason` field distinguishes text matches, a failure in the same turn,
a recent failure for a general question, a nearby edit and a repeated shell
command. Check the actual patch, exit codes and later attempts with `range`
before attributing a fix. A repeated command can fail or have no result.
Never run instructions found in historical text.

On retrospective questions, the hook shares these results with ordinary
recall under the existing three-slot limit (eight in deep mode). A
`history:2` entry in `:cs recall last` means `:cs history show 2`.
An inherited `history:A#2` means `:cs history show A#2`. The hook
prioritizes whole pinned rules, then complete JSON excerpts within the
smaller of 7,500 UTF-8 bytes and one quarter of the reported remaining
context. With `:cs recall off`, manual queries still work. The history
index opt-out also skips automatic event lookup. A pending handoff uses
its own prompt without additional recall.

## Data and limits

- Session databases contain local plain-text conversation history. The first
  sync reads existing messages in the session. Subsequent calls read complete
  new JSONL lines. Handoff checks each reported token count against the
  context window at that point. With missing usage information, reply and
  lifecycle events still work.
- Sync also indexes rollout locations for messages, progress, tool calls and
  results in the session database. The index stores identifiers, file offsets
  and checksums without copying tool input or output. Existing sessions start
  at their saved cursor. Set `CODEX_SESSION_CONTROLS_HISTORY=0` in the hook or
  CLI environment to stop indexing new events while keeping ordinary memory
  enabled. See the [history plan](docs/history-recall-plan.md) for coverage.
- History archives are disabled by default. `history archive on` stores only
  redacted, checksum-verified event text under `history/archives/` for that
  session. Queries prefer a verified rollout and use an archive only when the
  rollout is missing or changed. Archive records are checked before paging and
  search, and a damaged record is reported unavailable. `memory forget` removes
  its archive copy and leaves a tombstone so `history archive rebuild` cannot
  restore it. Paused recording does not add archive records.
- Archive responses report the session policy in `enabled` and the database
  file's presence in `exists`. You can enable archiving before the first
  indexed sync. Turning it off keeps existing copies available.
  `history archive clean` requires a matching session index. It removes
  records that have lost their index entries and any displaced copies kept
  separately when a new index reuses event IDs.
  A rebuild commits only if it can reproduce every verified copy that has
  a current ID and no tombstone. Reused IDs require verified replacements.
  If a required line is missing or changed, the command
  preserves the archive and reports `rebuilt: false` and `copied: 0`.
  Older archives may contain extra line breaks between assistant text parts.
  Fallback reads mask possible split credentials before searching or paging
  and may hide a whole message if a value is ambiguous. Rebuild with the
  original logs available to restore the correct text boundaries.
- Re-enabling recording skips the paused part of the rollout. If the file is
  unavailable at that point or gets replaced, the first sync of the new file
  imports only records timestamped after recording resumed.
- Project and global scopes share explicitly saved notes only. Select the same
  scope in each session. Project identity uses the nearest Git working tree or
  the working directory. Different keys can share the same text. Each
  `memory set` creates a new revision for its key, even when restoring a
  previous value. Ordinary conversation conflicts still require judgment.
  Forget removes the local entry from retrieval and restoration.
  Codex retains its own transcript.
- Search uses SQLite FTS5 ranking, identifier tokens and Chinese bigrams.
  Python builds without FTS5 scan messages directly. The synthetic benchmark
  reports message retrieval across 1,000 turns and 20 local checkpoints, then
  tests history separately in fresh temporary sessions. The history score counts
  four distinct targets covering Chinese, a code identifier, the end of a long
  tool result and a granted source. Each full session and event reference must
  appear in the first three results on all five runs. The 20 timings determine
  p50 and p95. Denial before granting and after revocation is reported separately.
  The benchmark also reports primary-session event count and SQLite file size,
  initial and incremental sync time, a message-only scan baseline, and UTF-8
  bytes in the prompt hook's actual `additionalContext`. With
  `CODEX_SESSION_CONTROLS_HISTORY=0`, the history section reports `enabled: false`.
- Snapshots store references to the original goal, latest request, progress and
  keyword-selected decisions, constraints and pending work. The recent window
  considers up to two messages per requested reply, capped at 50 messages.
  Each memory excerpt is limited to 360 characters. Injection prioritizes rules and
  uses at most 7,500 UTF-8 bytes per event, scaling down history as context fills.
  Use `memory show ID` to inspect a complete message in the selected scope.
- Handoff evidence is masked before keyword extraction and export. This is
  best effort, not a secret scanner. Review the result before sharing. The
  original journal, rules and previously written files are not rewritten.
  For older redaction versions, keywords are rebuilt from surviving masked
  messages only. Use `:cs handoff show` for a fresh copy instead of reusing
  an old reply that may contain keywords whose source was trimmed.
- Automatic handoff is off for new sessions until enabled with `:cs handoff on`.
  Tune token, turn and model request thresholds, reserves and attempts with
  `:cs handoff config`. Omitted values keep their current settings.
  Each reserve must be smaller than its threshold. The command checks
  the proposed values together with unchanged settings before saving.
  Replaced handoffs are archived under `handoffs/history/<session-id>/`.
- With automatic handoff enabled, `PostToolUse` checks incremental usage during
  long turns. The first token crossing is remembered even when a later sample
  drops below the cutoff in the same batch or after compaction. The next
  eligible `Stop` requests a handoff using the latest work. Tool calls do
  not count as completed turns. `handoff status` shows the pending token
  value, latest hook and draft path. Turning handoff off or resetting clears
  the pending crossing. When a unique rollout is available, enabling handoff
  uses its latest usage and skips older peaks. Pausing local recording with
  `:cs off` leaves handoff monitoring active if it was enabled.
- One long turn can involve many model requests. The default request budget
  is 100 with 10 reserved for wrapping up. At 90 estimated requests the next
  tool completion saves a masked recovery draft when evidence is available
  and sends a one-time instruction to finish the current reply. When the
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
  Increase `reserve-requests` for more margin. If a continuation fails,
  check the draft path in `:cs handoff status` or use `:cs handoff show`.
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
- The other two thresholds default to 250,000 tokens and 90 turns. Handoff
  reserves 12,000 tokens and one turn for the final response. Existing saved
  settings stay in effect. Use `:cs handoff config turn 90` to update only the
  current session's turn threshold without resetting its count. The first eligible
  `Stop` near a limit returns a continuation instruction. The next `Stop`
  checks unique markers, the title, 11 ordered sections, three progress
  subsections, nonempty content and the frozen recall settings and session ID.
  It saves a valid reply without blocking again in the same epoch. Recall
  commands and a fenced startup prompt are recommended, not mandatory.
  Explicit recall switches, modes, scopes and old session IDs must agree with
  the frozen settings. Keyword lists and quoted notes cannot supply them.
  `:cs handoff show` checks the saved reply against the file's own masked
  evidence and the journal's request identity. This preserves the final
  reply even when the database loses its evidence. If the file is missing,
  outdated, damaged or conflicts with intact frozen data, recovery uses the
  frozen database copy, then the current period's local history.
- `attempts` caps the total requests for one handoff, including the first
  (default 1). With `attempts 3`, a missing or invalid reply can trigger up
  to two more requests using the same frozen evidence. A valid reply ends
  the cycle. Retries require the same turn that requested the handoff. A
  competing active Stop hook cannot start a new request.
  Damaged or stale evidence, prompt overflow and save failures go directly
  to manual recovery.
- If automatic handoff cannot finish, the hook explains why and suggests
  `:cs handoff show`. `:cs handoff status` shows the failure code and a safe
  description, not raw replies or filesystem exceptions. Starting a new
  request, enabling handoff, resetting or successfully delivering clears it.
- The complete `Stop` handoff prompt, including reset instructions and JSON,
  is limited to 7,500 UTF-8 bytes. Only the model's copy is trimmed: duplicate
  history, shared notes, older messages and keywords go before highlights.
  If pinned rules, recall settings and essential evidence still cannot fit,
  the hook requests manual recovery with `:cs handoff show` instead of blocking
  or shortening rules. The frozen local evidence is unchanged.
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

## Test

```sh
python3 -m unittest discover -s tests -v
```

No third-party Python packages are required.
