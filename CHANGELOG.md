# Changelog

## Unreleased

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
