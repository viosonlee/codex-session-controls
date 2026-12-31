# Setup and troubleshooting

[Home](../README.md) · [中文首页](../README.zh-CN.md) · [Commands](commands.md) · [Privacy](../SECURITY.md)

## Choose how to run it

| Environment | How to use the controls |
| --- | --- |
| Interactive Codex CLI (TUI) | Type `:cs help` in the prompt after installing and trusting the hooks. |
| Desktop app or IDE extension | Try `:cs help` in a local session. The client needs to run `UserPromptSubmit` and display its blocking reason. These interfaces have not been individually verified here. |
| Plain terminal | Use the [Python CLI](#terminal-access). The shell does not interpret `:cs` commands. |
| Client without local command hooks | Use manual `sync` and queries where the rollout is available. Automatic recall and handoff require lifecycle events. |

The runtime requires Python 3.10+ with `sqlite3`. FTS5 speeds up search and
the tool can fall back to scanning messages. Git is needed for cloning and
in-place updates. The examples use a POSIX shell. Linux is the tested
environment for this guide. macOS, WSL and native Windows have not been
verified here. The installer uses POSIX shell quoting and the session lock
uses `fcntl` where available.

## Install from source

Keep the checkout in a stable location. Review [what gets recorded](../SECURITY.md)
before running the installer. The user hook file applies to sessions sharing
that Codex home, including sessions in other projects.

```sh
git clone https://github.com/viosonlee/codex-session-controls.git
cd codex-session-controls
python3 --version
python3 -c "import sqlite3; print(sqlite3.sqlite_version)"
python3 -m codex_session_controls.cli install
python3 -m codex_session_controls.cli doctor
```

The installer merges its handlers into `$CODEX_HOME/hooks.json`, normally
`~/.codex/hooks.json`. It preserves unrelated handlers. It records the absolute
paths of the interpreter and `hook.py`. Changes to this checkout apply on
the next hook invocation.

## Install from a wheel

Use this alternative if you already have a release wheel. For example, with
the [0.7.0 wheel](https://github.com/viosonlee/codex-session-controls/releases/tag/v0.7.0)
in the current directory on a POSIX system, run the following
in a directory **outside the source checkout**.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install ./codex_session_controls-0.7.0-py3-none-any.whl
.venv/bin/codex-session-controls install
.venv/bin/codex-session-controls doctor
```

Keep the environment available. Run `.venv/bin/codex-session-controls` in
place of `python3 -m codex_session_controls.cli` in the examples. A release
wheel includes the features in that release. See the [changelog](../CHANGELOG.md)
before trying a command from the development branch.

## Upgrade to 0.7.0

Use the same checkout or virtual environment that owns the handlers in
`/hooks`. This keeps the registered paths valid. For a Git installation,
run these commands from the checkout on your tracked branch.

```sh
git pull --ff-only
python3 -m codex_session_controls.cli --version
python3 -m codex_session_controls.cli install
python3 -m codex_session_controls.cli doctor
```

For a wheel installation, download the [wheel and SHA256SUMS](https://github.com/viosonlee/codex-session-controls/releases/tag/v0.7.0).
Run the following from the download directory with the existing environment
activated. The first command checks the wheel against the published digest
on Linux. Continue only if it reports `OK`.

```sh
grep -F '  codex_session_controls-0.7.0-py3-none-any.whl' SHA256SUMS | sha256sum -c -
python -m pip install --upgrade ./codex_session_controls-0.7.0-py3-none-any.whl
codex-session-controls --version
codex-session-controls install
codex-session-controls doctor
```

Confirm the CLI reports `codex-session-controls 0.7.0` and the diagnostic
output includes `missing hooks: none`. Review `PostModelRequest` in `/hooks`
for the earlier reminder. When upgrading from before 0.6.0, also check
`PreToolUse` and `SubagentStop`.

In Codex, send `:cs handoff status` and `:cs default` separately. Saved
attempt limits, including a limit of one, still apply. New installations
allow three attempts. Automatic launch starts off. Use `:cs launch check`
to inspect local clients without starting a task. See the
[continuation guide](handoff.md#enable-automatic-continuation) before opting in.

## Verify the installation

Run `/hooks` in Codex CLI to review the definitions and trust the ones you
intend to run. Check again when a definition changes. The official
[Codex hooks guide](https://learn.chatgpt.com/docs/hooks) describes trust and
lifecycle events. The project registers these ten handlers.

| Event | What this tool does |
| --- | --- |
| `SessionStart` | Initializes settings and can restore excerpts on resume or compaction. |
| `UserPromptSubmit` | Handles `:cs` commands locally or adds rules, relevant excerpts and an optional [counts line](handoff.md#end-of-reply-counts) to an ordinary prompt. |
| `PostModelRequest` | Checks for the first progress update or tool call after a successful model request. |
| `PostToolUse` | Checks for a reminder after a tool completes, checks usage and can save a draft or issue a wrap-up notice. |
| `PreToolUse` | Blocks subagent delegation on matching models when the block is enabled. |
| `Stop` | Records the answer, checks handoff first, evaluates the one-time input reminder and can show [message counts](handoff.md#end-of-reply-counts) below the reply. |
| `SubagentStop` | Checks a direct child for an optional follow-up only when delegation is allowed. |
| `PreCompact` | Saves a checkpoint before native compaction when recording is active. |
| `Interrupt` | Attempts to save a recovery draft when a handoff is active. |
| `SessionEnd` | Attempts a final recovery checkpoint if there is work to preserve. |

Send `:cs help` **by itself** in a Codex prompt. The hook returns a local
message prefixed with `[cs]`. Only intercepted commands skip the model turn.
A normal prompt exercises the recording path. After a normal reply,
`:cs doctor` can show observed events for that session. A successful help
response alone does not test the remaining nine handlers.

<a id="pirten-reviews"></a>

## Shared model prefixes and the input reminder

Rerun `install` after upgrading. Review `PostModelRequest`, `PreToolUse` and `SubagentStop` in
`/hooks`. Registration alone cannot establish trust. Inspect existing
prefixes on upgrade because all three automatic features now use
`handoff.model_prefixes`. The built-in list is empty.

- Set `:cs default handoff model-prefix demo` for new sessions or
  `:cs handoff config model-prefix demo` for the current one. The match
  checks the start of the model name, including case. The example matches
  `demo`, `demo-east/model` and `demo-new`. It skips `Demo` and
  `other/demo` even when the provider is named `demo`.
- Use any [valid prefix list](handoff.md#automatic-mode). An empty list
  disables all three automatic actions. An explicit handoff override
  remains in force until `:cs handoff auto`.
- Inspect `:cs pirten status` for the prefix and switches, `:cs pirten logs`
  for attempts and `:cs handoff status` for the model and shared request
  estimate. The optional [Magpie provider list](handoff.md#how-usage-is-counted)
  is a separate local setting. See the [command reference](commands.md#input-reminders-and-subagents).

### Sending one reminder

After the first user input, `PostModelRequest` checks the thread for a progress
update or a tool call. `PostToolUse` can also check when the tool completes,
including when the client skips `PostModelRequest`. For a direct answer,
`Stop` handles the check. The first eligible callback can send one prompt
if the thread still has only one user input.

> 注意依照指令推进，有不明白的地方请询问用户

The Stop report waits for the input to appear and for an answer after that input.
Commentary, duplicate callbacks and earlier answers cannot satisfy the wait.
An early reminder preserves the task's first answer for recall and handoff.
Progress updates and tools do not increase the completed turn count.
Two inputs rule out a reminder, regardless of the assistant message count.
The hook never requests more replies to reach a message count.

Checkpoints and handoff run first. A pending handoff or the
[shared request cutoff](handoff.md#how-usage-is-counted) suppresses further
prompts. `Interrupt` and `SessionEnd` cancel pending work. A prompt can
consume additional model requests.

On local Paseo, the hook verifies the running agent's Codex thread in
`PASEO_HOME` before calling `paseo send --behavior steer --no-wait`.
For a local Codex app-server, install the optional `websockets>=12` dependency
in the hook interpreter. The wheel provides the `pirten` extra. The server
must own the running thread and accept `turn/steer` for its expected turn ID.
A client using a private stdio server may have no available steering channel.

Missing evidence or delivery problems release the turn. The log can report
`no_socket`, `no_websockets` or `unavailable` before any prompt is sent.
Only a new completed answer can allow another check after those failures.
A timeout or uncertain acknowledgement does not trigger a resend.

### Subagent policy

On a match, `PreToolUse` checks the calling model and denies creating,
resuming, messaging or assigning work to subagents. The model requested
for a child cannot change this decision. The matcher covers `Agent`, bare
function names and dotted or flattened forms such as
`collaboration.spawn_agent` and `collaborationspawn_agent`. Listing, waiting,
interrupting and closing remain available. This requires a trusted hook
and a client that sends the event. See the [Codex hooks guide](https://learn.chatgpt.com/docs/hooks)
and the [reported namespace behavior](https://github.com/openai/codex/issues/57539).

With `:cs pirten config block-subagents off`, a direct child's optional
follow-up is controlled by `:cs pirten config subagents on|off`. If enabled,
`SubagentStop` can queue a second assignment for a matching child with one
input. After two parent inputs, the matching parent can receive a Stop
instruction to call `followup_task` on that same child and wait. This
depends on the parent retaining access to the child. Blocking delegation
takes precedence over that setting and suppresses queued assignments.

### Limits and logs

- Set `CODEX_SESSION_CONTROLS_PIRTEN=0` or create `pirten.off` in the data
  directory shown by `:cs doctor` to disable reminders and child follow-ups.
  These switches leave subagent blocking and automatic handoff unchanged.
- `CODEX_SESSION_CONTROLS_PIRTEN_MAX` can lower the per-thread ceiling of
  16 attempts. A reservation counts even if delivery fails. The ceiling
  never causes another prompt.
- `CODEX_SESSION_CONTROLS_PIRTEN_REQUIRE_EVIDENCE` defaults to `0`. Setting
  it to `1` stops further attempts after two without fresh task input or
  tool results. The hook's own prompts do not count as fresh evidence.

`pirten/<thread-id>.json` stores counts, message digests, attempts and
outcomes. `delivery_pending` covers delivery and waiting for a reply.
`waiting`, `parent_requested`, `awaiting_child` and `requested` track child
assignments. `passed` means no more input is needed locally. `cancelled`,
`no_progress` and `limit` describe other stopping conditions.

The counter uses thread-owned `UserMessage` and `AgentMessage` completions
and supports older message records. It separates commentary from final
answers and filters inherited history, environment text, hook prompts,
reasoning and duplicate representations. Parent assignments count toward
a direct child's inputs. The local estimate cannot confirm provider billing.

## Terminal access

Run these examples from the checkout. A shell launched in a Codex thread
can use `current` when `CODEX_THREAD_ID` is set. This also applies to bare
`sync` and `mcp` without a session argument.

```sh
python3 -m codex_session_controls.cli --version
python3 -m codex_session_controls.cli current status
python3 -m codex_session_controls.cli current handoff status
python3 -m codex_session_controls.cli current recall stats
python3 -m codex_session_controls.cli current history stats
```

To configure [automatic handoff](handoff.md#automatic-mode) after installation,
choose your own model name prefixes. The first two commands below set and
check the local defaults for new sessions. The others apply the same rule to
the current thread and remove its manual override. Use `demo-` alone to match
one prefix, `demo-,Lab/` for either prefix, or `""` to clear the list.

```sh
python3 -m codex_session_controls.cli default handoff model-prefix demo-,Lab/
python3 -m codex_session_controls.cli default
python3 -m codex_session_controls.cli current handoff config model-prefix demo-,Lab/
python3 -m codex_session_controls.cli current handoff auto
python3 -m codex_session_controls.cli current handoff status
```

In an external terminal, replace `SESSION_ID` with the full ID of a session
you administer. Use `sync` only when you intend to index that session's
local rollout. The first sync can import existing messages. If discovery
cannot identify a unique file, supply `--transcript PATH` to `sync` with the
matching rollout. A paused session rejects manual sync.

```sh
python3 -m codex_session_controls.cli command SESSION_ID status
python3 -m codex_session_controls.cli sync SESSION_ID
python3 -m codex_session_controls.cli command SESSION_ID memory search WebSocket
```

For an agent in a receiving session, use `current` and the [grant procedure](history.md#authorizing-a-handoff)
to access a predecessor. Never change the reader ID to bypass a missing grant.

## Another computer or a moved checkout

Install the code on the target machine, then review the hooks there. Use a
checkout containing the changes you need. A clone only includes commits
available on the remote. Local session databases, grants, skills copied into
your home directory and handoff files do not sync with Git.

When moving the tool on one computer, remove the old handlers **before**
moving the directory or replacing the interpreter. Install again from the
new location. Copying an old `hooks.json` can leave stale paths or duplicate
handlers.

## Updates and removal

For a Git checkout, `:cs update --check` fetches the tracked branch from
`origin` and compares commits. It leaves the working tree unchanged.
`:cs update` fast-forwards a clean checkout. The command refuses a detached
HEAD, another upstream remote or local-only commits. With no upstream it
uses the same branch name on `origin`. For a wheel, upgrade in the same
environment using your package manager.

Before using the [cleanup commands](commands.md#storage-and-retention),
upgrade every hook and CLI that shares the same data directory to 0.5.0
or later. Older versions do not recognize the markers for expired sessions.

When upgrading from 0.1 or the four-hook version, rerun `install` with the
same interpreter and review the handlers. The installer recognizes the former
`codex_vcc/hook.py` path in the same checkout. The old `:vcc` prefix now
passes through as prompt text.

To remove the registered handlers, use the same checkout and interpreter
used for installation. For a wheel, use its `codex-session-controls uninstall`
entry point before removing the environment.

```sh
python3 -m codex_session_controls.cli uninstall
```

Uninstall leaves the [session files](../SECURITY.md#local-files) in place.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The model responds to `:cs help` | Check registration with `doctor` and trust with `/hooks`. Confirm the client uses the same `CODEX_HOME` and can run the registered interpreter. Use `:cs` at the start of a separate prompt. |
| `missing hooks: none` but no recent events | Registration and execution are separate checks. Send a normal prompt and inspect `:cs doctor` from that session. External `doctor` without a thread ID uses the `global` diagnostic context. |
| `missing CODEX_THREAD_ID` | Use `current` inside the active thread. For your own sessions in an external terminal, see [terminal access](#terminal-access). |
| `handoff auto` is unknown | Check `:cs help`, the installed checkout or wheel, and the path listed in `/hooks`. The 0.3.0 wheel predates this command. |
| Usage shows `unknown` | The rollout may be missing, delayed or lack usage records. Inspect `transcript` in `:cs doctor`. Unknown usage is not a zero balance. |
| A matching model stays off | Check `model prefix`, `handoff mode`, `config error` and pending work in `:cs handoff status`. The prefix list starts empty. Changing defaults affects new sessions only. See [automatic mode](handoff.md#automatic-mode). |
| A session crossed the token cutoff but kept working | Check `pending tokens`, `last hook` and the recovery draft. A formal handoff needs an eligible Stop. See [recovery checks](handoff.md#diagnose-a-stalled-handoff). |
| A new session looks empty | Check `:cs launch status` in the source and inspect the target before sending anything. A timed-out launch may still start. |
| History has no events | Check `:cs history stats`, recording mode, the rollout and `CODEX_SESSION_CONTROLS_HISTORY`. Manual queries read the existing index. |
| A hook failed | Check the event name, time and error category in `:cs doctor`. Reproduce with synthetic data before [reporting a problem](../CONTRIBUTING.md). |
