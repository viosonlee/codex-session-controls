# Contributing to Codex Session Controls

[Home](README.md) · [中文首页](README.zh-CN.md) · [Security and privacy](SECURITY.md)

## Report a problem or suggest a change

For a bug, include the commit or package version, Python and OS versions,
client, installation method, and the smallest **synthetic** example that
reproduces the behavior. Mention whether the response included `[cs]`.
For a feature, describe the task and what you expected to see in Codex.

Keep real session IDs, SQLite files, logs, handoffs and unedited `doctor`
output out of reports. Follow the [private reporting guidance](SECURITY.md#report-a-sensitive-issue)
for sensitive issues.

## Develop locally

Use Python 3.10+ with SQLite and Git. Commands below run from the checkout.
No hook installation or third-party packages are needed for tests. If a
live Codex installation points at this directory, edits take effect on its
next hook invocation. Use a separate checkout to isolate development.

```sh
python3 -m codex_session_controls.cli --version
python3 -B -m unittest discover -s tests -p 'test_handoff_model_policy.py' -v
python3 -B -m unittest discover -s tests -v
```

For an isolated smoke test, pipe a synthetic prompt to the actual hook.
The temporary directory is removed when the Python process finishes.
The expected response has `decision` set to `block` and a `reason` starting
with `[cs]`.

```sh
python3 -B - <<'PY'
import json
import os
import subprocess
import sys
import tempfile

with tempfile.TemporaryDirectory() as root:
    env = dict(os.environ, HOME=root, CODEX_HOME=root,
               CODEX_SESSION_CONTROLS_HOME=root, CODEX_THREAD_ID="demo")
    event = dict(hook_event_name="UserPromptSubmit", session_id="demo",
                 cwd=root, prompt=":cs handoff status")
    result = subprocess.run(
        [sys.executable, "-B", "codex_session_controls/hook.py"],
        env=env, input=json.dumps(event), text=True, capture_output=True, check=True,
    )
    response = json.loads(result.stdout)
    assert response["decision"] == "block"
    assert response["reason"].startswith("[cs] handoff:")
    print(response["reason"])
PY
```

## Source map

| Area | Start here | Related checks |
| --- | --- | --- |
| Hook input and CLI dispatch | [hook.py](codex_session_controls/hook.py), [cli.py](codex_session_controls/cli.py), [commands.py](codex_session_controls/commands.py) | [Command tests](tests/test_codex_session_controls.py) |
| Recording, recall and snapshots | [lifecycle.py](codex_session_controls/lifecycle.py), [transcript.py](codex_session_controls/transcript.py), [memory.py](codex_session_controls/memory.py) | [Memory](tests/test_memory.py), [recall](tests/test_history_recall.py) |
| Compaction recovery and storage | [fidelity.py](codex_session_controls/fidelity.py), [storage.py](codex_session_controls/storage.py) | [Fidelity](tests/test_fidelity.py), [retention](tests/test_storage.py) |
| Handoff policy and recovery | [state.py](codex_session_controls/state.py), [handoff.py](codex_session_controls/handoff.py) | [Model policy](tests/test_handoff_model_policy.py), [events](tests/test_handoff_events.py), [validation](tests/test_handoff.py) |
| Session launches and input reminders | [launcher.py](codex_session_controls/launcher.py), [launch_native.py](codex_session_controls/launch_native.py), [paseo.py](codex_session_controls/paseo.py), [pirten.py](codex_session_controls/pirten.py) | [Launches](tests/test_launcher.py), [reminders](tests/test_pirten.py) |
| History and access | [history.py](codex_session_controls/history.py), [history_query.py](codex_session_controls/history_query.py), [history_access.py](codex_session_controls/history_access.py) | [Access](tests/test_history_access.py), [queries](tests/test_history_query.py) |
| Exports and interfaces | [redaction.py](codex_session_controls/redaction.py), [archive.py](codex_session_controls/archive.py), [mcp.py](codex_session_controls/mcp.py) | [Masking](tests/test_redaction.py), [archive](tests/test_history_archive.py), [MCP](tests/test_mcp.py) |
| Installation and updates | [install.py](codex_session_controls/install.py), [update.py](codex_session_controls/update.py) | [Registration](tests/test_codex_session_controls.py), [Git updates](tests/test_update.py) |

## Measure retrieval changes

```sh
python3 -B -m codex_session_controls.cli benchmark
```

Search uses SQLite FTS5 ranking, identifier tokens and Chinese bigrams.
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

## Prepare a pull request

- Explain the observed behavior and the change. Add a regression case for a
  bug and report which tests ran, including any untested client or platform.
- Use temporary directories and synthetic rollouts for write, migration,
  reset, revocation, deletion and hook tests. Never use someone's live
  session as a fixture.
- For storage or history changes, check older settings, existing SQLite
  data, session boundaries and masking. For rollout changes, exercise an
  append, partial line and replacement.
- Update relevant examples and CLI help together. Keep the
  [English](README.md) and [Chinese](README.zh-CN.md) entry points in sync.
  Describe user-facing changes in [Unreleased](CHANGELOG.md#unreleased).
- Review the diff and run `git diff --check` before submitting.

## Check a distribution before sharing

Build from a clean checkout with `python3 -m build` in a dedicated build
environment. Inspect the file list with `tar -tvzf dist/*.tar.gz` and
`python3 -m zipfile -l dist/*.whl` when the directory contains one of each.
Both packages should include the MIT license. Keep session data, environment
files and handoff drafts out of both packages. On Linux, `setup.cfg` requests
`root/root` for the archive headers so they omit the local account. Check the
owner and group in the listing, especially on systems without those names.
