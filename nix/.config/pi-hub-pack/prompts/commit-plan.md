---
description: Propose atomic Conventional Commit groups for current uncommitted changes without pushing
---
Inspect `git status` and `git diff` (staged and unstaged) in the current repository.
Group all changes into clean, atomic Conventional Commits (matching `aic`/`aim` style), explaining the "why" in each commit message and listing the exact files belonging to each group.
Do NOT commit or run `git push` unless explicitly instructed.
