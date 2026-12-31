# Codex Session Controls

**English** · [简体中文](README.zh-CN.md)　|　[Setup](docs/setup.md) · [Commands](docs/commands.md) · [Handoff](docs/handoff.md) · [History](docs/history.md) · [Changelog](CHANGELOG.md)

Keep track of a long Codex session, find the command that failed, and carry the
next step into a fresh conversation. Codex Session Controls uses local hooks,
Python 3.10+ and SQLite. The core hooks use the Python standard library.

| What you want to do | Type in Codex |
| --- | --- |
| Check remaining tokens, turns and estimated requests | `:cs handoff status` |
| See user inputs, assistant replies and progress updates at the last normal stop | `:cs handoff status` under `last stop` |
| Find a past failure and inspect its evidence | `:cs history errors` |
| Pin an instruction for this session | `:cs rule add Run tests before handing off` |
| Save a checkpoint for later recall | `:cs snapshot` |
| Ask the agent to check this session’s history after each compaction | `:cs fidelity on` |
| Queue one review of details already lost | `:cs fidelity recover` |
| Preview a summary to copy into another session | `:cs handoff show` |
| Start an independent session with the current model and reasoning effort | `:cs new` or `:cs new Check the latest build` |
| Send the validated final handoff to a new session | `:cs handoff launch` |
| Check the clients or see the last launch result | `:cs launch check` or `:cs launch status` |
| Check local disk usage and the cleanup policy | `:cs storage status` |
| Preview cleanup without changing files | `:cs storage clean --dry-run` |

## Quick start

Use a local Codex client with command hooks. Review the [storage and privacy notes](SECURITY.md)
before enabling recording. Run these commands in a terminal. If you already have
the source, start in its root directory and skip the first two lines.

```sh
git clone https://github.com/viosonlee/codex-session-controls.git
cd codex-session-controls
python3 -m codex_session_controls.cli install
python3 -m codex_session_controls.cli doctor
```

1. Check for `missing hooks: none`. Keep this checkout and Python interpreter
   in place because the hooks use their absolute paths.
2. Open Codex CLI, run `/hooks` and review the ten handlers before trusting them.
3. In the **Codex prompt**, send `:cs help` on its own. A response starting
   with `[cs]` confirms that the hook intercepted the command locally.

If Codex treats the command as a regular prompt, check [client compatibility and troubleshooting](docs/setup.md#troubleshooting).
The [terminal commands](docs/setup.md#terminal-access) also work without prompt interception.

### Start a new session

Use `:cs new` for an empty session. Adding a task sends the first message.
Launches use the same directory and inherit the model and reasoning effort
when available. The default backend tries local Paseo first and falls back
to native Codex only when Paseo is unavailable before creation.

Automatic launch starts off. After setting a model prefix, send
`:cs handoff auto-launch auto` to continue on matching models after a verified
handoff. Use `:cs default handoff auto-launch auto` for future sessions.
Switch either setting to `off` to keep launches manual. Sending a task or
handoff may incur model charges. See [launch and recovery](docs/handoff.md#start-a-new-session).

### Model prefixes, one reminder and subagent blocking

Automatic handoff, the input reminder and subagent blocking share one
case-sensitive model prefix list. It starts empty. For example, send
`:cs default handoff model-prefix demo` to match `demo`, `demo-east/model`
and `demo-new` in new sessions. Use `:cs handoff config model-prefix demo`
for this session. Provider names alone do not enable these features.

- After the first progress update or tool call, the hook can send **one**
  reminder through the local client, “注意依照指令推进，有不明白的地方请询问用户”.
  A second user input cancels the need for a reminder. For a direct answer,
  `Stop` handles the check. After upgrading, rerun `install` and review
  `PostModelRequest` in `/hooks` to check progress before a tool finishes.
- Handoff and the [shared request cutoff](docs/handoff.md#how-usage-is-counted)
  take priority. Use `:cs handoff status` for estimates from configured Magpie providers and
  `:cs pirten status` or `:cs pirten logs` to inspect reminders.
- With handoff monitoring on, Codex gets a short [counts line](docs/handoff.md#end-of-reply-counts)
  to copy into ordinary replies. It shows the current turn and message counts
  from the last completed reply. Tool completions refresh the cumulative
  request estimate during long turns. The Stop notification reports the new request
  estimate and remaining budget after the current reply finishes.
  This uses some context and makes no extra model request. Use
  `:cs handoff counts hook` to keep counts out of the answer and rely on
  the client's Stop notification.
- On matching models `PreToolUse` blocks delegation by default. Inspect new
  or changed handlers in `/hooks` after rerunning `install`. The reminder
  switch `:cs pirten off` and the delegation switch
  `:cs pirten config block-subagents off` work independently.

See [configuration, client requirements and logs](docs/setup.md#pirten-reviews)
for delivery limits and the per-thread ceiling of 16 attempts.

## A first session

Ask Codex to work on a task. Then send each command below separately.

```text
:cs recall stats
:cs history search pytest
:cs handoff status
```

The first reports messages, snapshots, queries and deliveries. The second
searches indexed events for `pytest`. The last shows how close the session is
to each handoff trigger. A new session with a known model and the built-in
defaults shows these fields.

```text
[cs] handoff: off
handoff mode: auto
model prefix: unset
model: demo-large
automatic match: no
```

[Version 0.6.1](CHANGELOG.md#061) adds end-of-reply counts to the existing
Stop hook. If you are upgrading from before [0.6.0](CHANGELOG.md#060),
review the shared model prefixes and the new handlers in `/hooks`.
Fresh installs include no local settings.

## Defaults and controls

- **Memory.** New sessions take a local snapshot after 75 replies or at 80%
  context usage, with `keep 20`. Codex controls native compaction. Automatic
  recall can add up to three excerpts to a prompt. Use `:cs recall off` to
  pause recall or `:cs off` to pause local recording, snapshots and injection.
- **Fidelity.** Send `:cs fidelity recover` and then a normal prompt to review
  missing details once. Use `:cs fidelity on` to request a review after each
  compaction in this session. It starts off. Check `:cs fidelity status` or
  cancel with `:cs fidelity off`. The [recovery checklist](docs/commands.md#fidelity-after-compaction)
  includes available excerpts and prompts the agent to verify gaps. Further
  lookups depend on the agent and its tools.
- **Handoff.** Automatic handoff starts off with an empty prefix list. Use
  `:cs handoff config model-prefix demo-` for one prefix in this session.
  Use `:cs default handoff model-prefix demo-,Lab/` for two in new sessions.
  Both commands accept one or more comma-separated prefixes without spaces.
  A model name starting with any listed prefix matches, regardless of provider.
  Matching is case-sensitive. Manual `:cs handoff on` and `:cs handoff off`
  take priority until you run `:cs handoff auto`. See [automatic mode](docs/handoff.md#automatic-mode)
  for examples of replacing or clearing the list.
- **Privacy.** Session messages are stored locally in plain text. Pinned rules,
  recalled excerpts and handoff material can enter model context. History
  archives start off. A copied handoff grants no access to another session.

## Manage local storage

Automatic cleanup starts **off**. The policy covers every session under the
same plugin data directory. Start with `:cs storage status`, then
`:cs storage list` and `:cs storage clean --dry-run`. Check the proposed
session IDs, especially actions with `expire`. Use `:cs storage protect ID`
to keep a session intact and preview again.

**`:cs storage clean` permanently applies a fresh plan.** By default an
entire session must have ended at least 90 days ago and fall outside the
30 most recently ended sessions. Archived sessions also require pressure
on the separate 256 MiB archive budget. Retained sessions can still lose
older automatic snapshots and handoff versions. Current, active, protected,
pending and grant-linked sessions are skipped. Original Codex logs and
shared notes remain untouched.

Use `:cs storage optimize` to compact eligible databases without expiring
records. Only enable `:cs storage auto on` if you want the cleanup policy to
run at session end, at most once per 24 hours. `:cs storage auto off` stops
future runs. See the [storage reference](docs/commands.md#storage-and-retention)
for limits, retained files and reopening a cleaned session.

## Documentation

| Guide | Contents |
| --- | --- |
| [Setup and troubleshooting](docs/setup.md) | Second computer, client support, wheel install, upgrades and removal |
| [Command reference](docs/commands.md) | Status, snapshots, fidelity, recall, storage, rules, notes and defaults |
| [Handoff guide](docs/handoff.md) | Trigger budgets, model changes, drafts and recovery |
| [History guide](docs/history.md) | Verified events, authorization, revocation, archives and read-only MCP |
| [Security and privacy](SECURITY.md) | Local files, data sharing and reporting sensitive issues |
| [Contributing](CONTRIBUTING.md) | Source map, isolated tests, benchmarks and pull requests |

Prefer natural language? This checkout includes three Codex skills.
[Session handoff](.agents/skills/codex-session-handoff/SKILL.md) helps you
inspect and adjust the current session. [History recall](.agents/skills/codex-history-recall/SKILL.md)
helps you verify past work, manage fidelity and control access to a named
source. Try `$codex-history-recall Enable fidelity for this session` or
`$codex-history-recall Check the latest test result now and continue`.
[Session storage](.agents/skills/codex-session-storage/SKILL.md) can explain
disk use and preview retention changes. Try
`$codex-session-storage Preview cleanup and explain which sessions would expire`.

## License

Codex Session Controls is available under the [MIT License](LICENSE).
