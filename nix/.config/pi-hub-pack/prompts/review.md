---
description: Review staged or working-tree git changes for correctness, invariants, and security red lines
argument-hint: "[focus]"
---
Inspect the current repository's uncommitted and staged git changes (`git status`, `git diff`, `git diff --cached`).
Focus especially on: ${1:-correctness, edge cases, test coverage, repo invariants (GEMINI.md/CLAUDE.md), and security red lines}.

Report findings grouped by severity (Blocker / Warning / Nit) with exact file paths, line numbers, and concrete fixes. Do not modify files unless asked.
