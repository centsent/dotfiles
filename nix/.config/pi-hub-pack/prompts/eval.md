---
description: Run the project's test and eval suite and diagnose any failures
argument-hint: "[target]"
---
Detect the current repository and run its verification gates (${1:-full test and eval suite}):
- In `ai-hub`: run `uv run pytest -v` and `uv run ai-evals`.
- In `dotfiles`: run `make check` (or `make test` if only unit tests are requested).
- In other repositories: run the documented project test command.

Summarize pass/fail counts cleanly; for any failure, pinpoint the root cause with file paths and line numbers without applying speculative edits unless asked.
