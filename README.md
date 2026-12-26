# Codex Session Controls

Codex Session Controls is a small, dependency-free Python hook for storing
settings independently for each Codex session.

## What it does

- Intercepts `:cs ...` in Codex's `UserPromptSubmit` hook before a model turn.
- Stores per-session compression-policy settings, a recall switch, and up to 10
  pinned rules under `$CODEX_HOME/session-controls/`.
- Supports shared defaults for newly initialized sessions.
- Installs and removes only its own hook entry, preserving unrelated hooks.
- Can check for and fast-forward to updates from the configured Git `origin`.

**Important:** `native`, `replies`, `context`, and `hybrid` are currently
configuration values only. Custom compaction is not connected. The recall
switch and pinned rules are also stored but are not yet injected into Codex
context. Until those features are implemented, Codex's native compaction is the
only live compaction behavior.

## Install

From a checkout of this repository:

```sh
python3 -m codex_session_controls.cli install
```

Review/trust the hook in Codex with `/hooks` if Codex asks. Remove only this
project's hook with:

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
:cs off                     # select native Codex compaction
:cs replies 75 keep 20      # configure reply-count policy
:cs context 80              # configure context percentage policy
:cs hybrid 75 80 keep 20    # configure either threshold
:cs reset                   # restore this session's defaults
:cs recall off              # set this session's recall flag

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

Each session is isolated by its Codex session ID. The old `:vcc` command prefix
remains available as a compatibility alias. Use `:cs` in the Codex TUI; an
unknown slash command can be rejected before the hook runs.

The update command requires a Git checkout with an `origin` remote and a clean
working tree. It only fast-forwards the current branch; it refuses local edits
or commits not present on `origin`. The next hook invocation uses the updated
code.

## Test

```sh
python3 -m unittest discover -s tests -v
```

No third-party Python packages are required.
