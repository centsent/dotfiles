---
description: Run two-tier Codex pre-merge review (`ai-task review`) or structured cold-eyes BLOCKER/ADVISORY audit
argument-hint: "[repo task-id | focus]"
---
Run a strict two-tier (**BLOCKER** / **ADVISORY**) cold-eyes review for: ${1:-current repository changes}.

1. **Worktree task gate (preferred when reviewing an `ai/<task_id>` branch or when `<repo> <task_id>` is passed)**:
   - Check `git rev-parse --abbrev-ref HEAD` and `ai-task ls` (if installed).
   - If targeting a managed `ai-task` worktree, run `ai-task review <repo> <task_id> --agent codex` (add `--deep` for security/auth/concurrency/cross-repo changes) and report its verdict, review round, sensitive files, blockers, and advisories verbatim with concise next actions.
2. **Direct working-tree / branch review fallback**:
   - Inspect `git status`, `git diff`, and `git diff --cached` (or delegate cold-eyes review to the `subagent` tool with `role: "reviewer"` when available).
   - Audit correctness, edge cases, regressions, repo invariants (`GEMINI.md` / `CLAUDE.md` / `AGENTS.md`), and security red lines (no hardcoded home paths, no secret exposure, no `--no-verify`, no `git push`).

Output a clear verdict (**PASS** or **BLOCK**) followed by **BLOCKER** and **ADVISORY** findings with exact file paths, line numbers, and concrete fixes. Do NOT edit files or run `git push`.
