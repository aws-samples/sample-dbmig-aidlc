# dbmig-aidlc — instructions for Claude Code

This repository's AI-assistant rules live in one file, `AGENTS.md`, shared by every supported
assistant (Kiro, Codex CLI, opencode and Cursor read it directly). It is imported here so there
is a single source of truth:

@AGENTS.md

Notes for Claude Code:

- The framework's skills are available as Claude Code skills via `.claude/skills/` (thin
  pointers generated from the canonical `skills/` folder by `scripts/sync-harness-skills.py`).
  Invoke them by name (e.g. `db-migration-orchestrator`); each pointer tells you to load the
  full `skills/<name>/SKILL.md`.
- Start Claude Code from this folder (the repository root). Check `/memory` (or `/context`)
  shows this `CLAUDE.md` and the imported `AGENTS.md`.
