# Changelog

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
