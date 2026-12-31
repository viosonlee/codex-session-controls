# Changelog

## Unreleased

## 0.7.0

Codex Session Controls can now open a new session and send a verified
handoff to it. Automatic launch is opt-in. Existing handoff settings and
history access stay in place.

### Upgrade

Update your Git checkout or install the attached wheel in the same Python
environment. Rerun `install` and `doctor`, then review `PostModelRequest`
in `/hooks`. Check the [upgrade guide](https://github.com/viosonlee/codex-session-controls/blob/v0.7.0/docs/setup.md#upgrade-to-070)
or [中文升级说明](https://github.com/viosonlee/codex-session-controls/blob/v0.7.0/README.zh-CN.md#升级到-070).

### Starting and continuing sessions

- Check local clients with `:cs launch check`. Use `:cs new` for an empty
  session or `:cs new Check the latest build` to send a task. Launches reuse
  the working directory, model and reasoning effort when available.
- Review a completed handoff with `:cs handoff show` and send it with
  `:cs handoff launch`. For [automatic continuation](https://github.com/viosonlee/codex-session-controls/blob/v0.7.0/docs/handoff.md#enable-automatic-continuation),
  configure a prefix and opt in. The default limit is three consecutive
  automatic launches. Sending a prompt can incur model charges.
- Paseo receives the first prompt in the creation request, so a slow
  startup can finish after the hook times out. Only a confirmed prompt
  start is reported as `sent`. Native Codex is available as a fallback
  when Paseo is unavailable before creation. Check `:cs launch status`
  before retrying any uncertain result.

### Handoff and usage

- When a tool finishes after the token or request cutoff, the hook asks
  the model to wrap up and tries to save a draft. The next eligible Stop
  refreshes the draft and requests a formal handoff. If work stops early,
  follow the [recovery checks](https://github.com/viosonlee/codex-session-controls/blob/v0.7.0/docs/handoff.md#diagnose-a-stalled-handoff).
- The hook fills the Recall section from the saved evidence before validation
  and launch. Use `:cs handoff show` for the complete text. Status explains
  failed checks. The built-in limit is three attempts including the first.
  Saved limits still apply. Use `:cs default handoff attempts 3` to change
  the limit for future sessions.
- With handoff monitoring on, ordinary replies can show the current turn,
  previous message counts and an estimated request total refreshed after
  tool calls. Use `:cs handoff counts hook` for Stop notifications alone.
- The one-time input reminder can follow the first progress update or tool
  call. `PostToolUse` and `Stop` also check for a reminder.

## 0.6.1

### Upgrade

Update your checkout or install the 0.6.1 wheel in the same environment.
The existing Stop hook handles the new counts. If you are upgrading from
before 0.6.0, follow the [hook setup steps](https://github.com/viosonlee/codex-session-controls/blob/v0.6.1/docs/setup.md#pirten-reviews).

### Changes

- With handoff monitoring on and below the limits, supported clients show
  [one line below the final reply](https://github.com/viosonlee/codex-session-controls/blob/v0.6.1/docs/handoff.md#end-of-reply-counts).
  It shows cumulative user inputs and assistant messages, split into final
  replies and progress updates, plus estimated requests remaining when available.
- The summary makes no model request. It waits for a reply to a pending
  reminder, marks confirmed reminders and gives handoff priority. Interrupted
  turns and duplicate callbacks do not produce a new line.
- Use `:cs handoff status` to check `last stop` if the client hides hook messages.

## 0.6.0

### Upgrade

Update your checkout or install the 0.6.0 wheel. Rerun `install` with
the same interpreter. Review `PreToolUse` and `SubagentStop` in `/hooks`,
then run `:cs doctor` and `:cs pirten status`. Check existing model prefixes
before upgrading because they now also control reminders and delegation.

Fresh installations start with no model prefixes or Magpie providers.
Keep machine-specific settings in the local data directory. See the
[setup guide](https://github.com/viosonlee/codex-session-controls/blob/v0.6.0/docs/setup.md#pirten-reviews).

### Changes

- Automatic handoff, the input reminder and subagent blocking now use the
  same configurable, case-sensitive model prefixes.
- The first completed answer can trigger one reminder if the thread still
  has only one input. Removed continuations based on assistant message counts.
  Shared Magpie request estimates and handoff take priority.
- Block delegation by default for matching models, including flattened
  Codex tool names. Waiting for or stopping an existing agent stays available.
- Added optional [shared request estimates](https://github.com/viosonlee/codex-session-controls/blob/v0.6.0/docs/handoff.md#how-usage-is-counted)
  from locally configured Magpie providers. The thread meter continues
  working without gateway data.

## 0.5.0

### Upgrade

Update your checkout or install the 0.5.0 wheel in the same environment.
Upgrade all hooks and CLI installations sharing a data directory before
using cleanup. Run `doctor` and check for `missing hooks: none`. On a new
computer, follow the [installation guide](https://github.com/viosonlee/codex-session-controls/blob/v0.5.0/docs/setup.md).

Automatic fidelity reviews and automatic cleanup both start off.

### Changes

- Added opt-in, session-local fidelity reviews after compaction. Use
  `:cs fidelity on` for automatic reviews or `:cs fidelity recover` before a
  normal prompt for a one-time review. The checklist links available task
  excerpts to local history and highlights recent failures and follow-up checks.
  The history recall skill supports natural-language controls and can verify
  missing details immediately without queuing another review.
- Added directory-wide storage reports, cleanup previews, per-session
  protection, SQLite optimization and optional cleanup after `SessionEnd`.
  Review `:cs storage clean --dry-run` before applying the
  [retention policy](https://github.com/viosonlee/codex-session-controls/blob/v0.5.0/docs/commands.md#storage-and-retention).
  The session storage skill can explain affected sessions and settings.
- Retained manual, pre-compaction and handoff checkpoints during trimming.
  Expired sessions keep their settings and a retirement marker to prevent
  old references from pointing at unrelated new evidence.

## 0.4.0

### Upgrade

Use the 0.4.0 wheel or update your checkout. Check `:cs handoff status`
for the active mode. To follow model prefixes in a session that you
previously switched on or off manually, configure the list and run
`:cs handoff auto`. New sessions start with no matching prefixes unless
you set a local default.

### Changes

- Automatic handoff accepts one or more case-sensitive model prefixes
  across providers. The built-in list is empty, so monitoring starts off.
  Use `:cs handoff config model-prefix demo-` for this session or
  `:cs default handoff model-prefix demo-,Lab/` for new sessions. Any listed
  prefix can match. Existing single prefixes and manual switches are preserved.
  Users of the earlier built-in rule must configure their own prefixes.
- Handoff status shows the mode, model and prefix match. Hooks check new
  local rollout records when the event omits the model. Switching models
  preserves pending requests, saved handoffs and recovery evidence.
- Added natural-language history grants and revocations for a named
  session. The history recall skill can request confirmation before
  reading a predecessor. MCP history tools remain read-only.
- Corrected request estimates for mixed logs, inherited usage, reused
  response IDs and anonymous replays. Handoff drafts now survive threshold
  changes and queued manual requests. A tool check can restore a missing
  draft without repeating the wrap-up notice.
- Added an estimated model request budget to automatic handoff. A long turn
  can now save a recovery draft and receive a wrap-up instruction before
  the provider stops accepting requests. The default trigger is 90 estimated
  requests, with 10 reserved out of 100. Existing turn and token limits still apply.
- Added the MIT License to the source and Python distributions.

## 0.3.0

### Upgrade

Run `python3 -m codex_session_controls.cli install` from the updated checkout.
Review the seven handlers in `/hooks`, including PostToolUse, Interrupt and
SessionEnd. Use `:cs` for commands. The former `:vcc` prefix now passes
through as ordinary prompt text. In 0.3.0, automatic handoff and archiving
were off by default. Enable handoff for the current session with `:cs handoff on`.

### Changes

- Preserved handoff threshold crossings across compaction, recording pauses and batches of token samples. Added masked recovery drafts during long turns, compaction, interruption and exit.
- Added per-session hook diagnostics, a CLI version check and pending token and draft details in handoff status.
- Masked split sensitive fields in older journal entries and archive fallbacks before searching, paging or exporting evidence.
- Protected history archives from cleanup without a matching index and rolled back rebuilds when a reused ID lacks a verified replacement.
- Checked every lineage grant and intermediate index when granting or reading inherited history.
- Made archive rebuilds roll back if any verified copy would be lost. Fixed multipart text masking and paging, support for legacy indexes, and policy reporting before the first sync and after disabling archiving.
- Rejected handoff reserves that reach their thresholds and honored the configured attempt limit for missing or invalid replies.
- Allowed duplicate note text under different keys and restoring earlier values as new revisions.
- Reduced the built-in handoff threshold to 90 turns. The one-turn reserve puts the trigger at 89 completed turns. Saved settings remain unchanged.
- Fixed MCP file path filtering and matched each stdio reply to the request's framing.
- Corrected history benchmark scoring, event counts and hook byte measurements. Added long-output and cross-session checks including revocation.
- Prioritized verified rollouts and reused one read-only archive connection per source per query. Fallback rejects stale records whose original line no longer matches the index.

## 0.2.0

- Added automatic session initialization, local SQLite history, scoped notes, Chinese and code search, and pinned-rule injection.
- Added threshold checkpoints, PreCompact snapshots, and bounded context restoration after compaction and resume.
- Added command-line synchronization, diagnostics and an offline retrieval benchmark. Re-run install and review the four hooks in Codex.
- Added optional redacted history archives, source-checked fallback reads, read-only MCP history tools and structured retrieval benchmarks.

## 0.1.0

- Introduced Codex Session Controls with per-session state, a zero-model-cost `:cs` hook command, and a native-compaction option.
- Added stored compression policies, a recall flag, bounded pinned rules, defaults, and safe hook installation.
- Added guarded Git fast-forward updates with a check-only mode.
- Kept the former `:vcc` command prefix and `VCC_HOME` override as compatibility aliases.
