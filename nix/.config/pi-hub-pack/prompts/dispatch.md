---
description: Convert the current discussion into an isolated `ai-task start` worktree task plan and command
argument-hint: "[task-id] [agent]"
---
Turn the current discussion and agreed scope into an isolated worktree task plan ready for `ai-task start`:
- Optional arguments: task_id=${1:-<derive-short-kebab-id>}, agent=${2:-pi}.

Produce:
1. **Task Spec**:
   - Target repository name/path and short `task_id` (branch `ai/<task_id>`).
   - Owned files / allowed scope and explicit non-goals.
   - Required repo invariants (`GEMINI.md` / `CLAUDE.md` / `AGENTS.md`) and verification commands (tests, evals, smoke checks).
   - Red lines: never read or echo secret/credential files, never use `--no-verify`, never run `git push`.
2. **Ready-to-run `ai-task` Commands**:
   - Exact `ai-task start <repo> <task_id> --agent <agent> --prompt '...'` command (mention `--pi-sandbox` for unattended sandboxed Pi tasks and `--on <machine>` when targeting a remote Herdr node).
   - Follow-up verification commands: `ai-task diff <repo> <task_id>`, `ai-task review <repo> <task_id> --agent codex`, and `ai-task merge <repo> <task_id> --review`.

Do NOT execute `git push`, and wait for explicit confirmation before launching `ai-task start` unless the user already instructed you to dispatch immediately.
