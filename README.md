# Codex VCC

A standalone, low-overhead Codex integration for per-session VCC settings.

## What is implemented

- Per-Codex-session settings stored under `$CODEX_HOME/vcc/sessions/<session_id>.json`.
- A `UserPromptSubmit` hook that handles `:vcc ...` without calling the model.
- `native`, `replies`, `context`, and `hybrid` compression policy configuration.
- A bounded pinned-rule list (10 rules by default), isolated per session.
- Atomic state writes and a per-session file lock.
- A non-destructive installer that merges the VCC hook into `hooks.json`.

The policy and state layer are complete. The separate compaction worker that
will call the Codex App Server is deliberately not hidden behind these commands
yet; until it is installed, `native` remains the only live Codex behavior.

## Commands

After installing the hook, type these directly into the Codex prompt:

```text
:vcc                         # show this session's status
:vcc on                      # use reply-count mode with current/default values
:vcc off                     # stop VCC intervention; leave Codex native behavior
:vcc native                  # same as off
:vcc replies 75 keep 20      # reply-count policy
:vcc context 80              # context percentage policy
:vcc hybrid 75 80 keep 20    # either threshold
:vcc reset                   # reset this session to defaults
:vcc recall off              # per-session recall switch

:vcc rule add 所有回复使用中文
:vcc rule list
:vcc rule edit 1 未经许可不要提交代码
:vcc rule remove 1
:vcc rule clear

:vcc default replies 100 keep 30   # change defaults for new sessions
:vcc help
```

The command is intercepted by the hook and returns a `[vcc] ...` result. It
never becomes a model turn and therefore consumes no model tokens. Each Codex
session has a separate state file, even when sessions use the same directory.

## Install

From this directory:

```sh
python3 -m codex_vcc.cli install
```

The installer only edits `$CODEX_HOME/hooks.json` (or `~/.codex/hooks.json`)
and preserves unrelated hook entries. Codex may require reviewing/trusting the
new hook in `/hooks` before it runs. Use `python3 -m codex_vcc.cli uninstall`
to remove only the hook installed by this project.

The command syntax is intentionally `:vcc`, because Codex 0.180 rejects an
unknown `/vcc` command in the TUI before `UserPromptSubmit`. App Server clients
that forward the raw prompt may also use `/vcc`; the parser accepts both.

## Test

```sh
python3 -m unittest discover -s tests -v
```

No third-party Python packages are required.
