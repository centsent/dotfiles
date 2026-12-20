---
name: gentoo-ai-hub-dev
description: Development rules, CUDA host-Python constraints, module boundaries, and verification gates for Gentoo Linux and the ~/workspace/ai-hub repository. Use when modifying ai-hub Python modules, telemetry, web UI, or Gentoo Nix/uv environments.
---

# Gentoo & AI Hub Development Guardrails

Apply these invariants whenever editing `~/workspace/ai-hub` or running Python/CUDA toolchains on Gentoo Linux.

## Host Python & CUDA

- On Gentoo (`/etc/gentoo-release`), always pass `--python /usr/bin/python3 --no-python-downloads` to `uv sync` and `uv venv` so host glibc loads `/usr/lib64/libcuda.so.1` cleanly:
  ```bash
  uv sync --python /usr/bin/python3 --no-python-downloads --extra assistant --extra web
  ```
- Run verification gates after edits:
  ```bash
  uv run pytest -v
  uv run ai-evals
  ```

## Module Invariants

- **Stdlib-only base modules**: Keep `ai_task.py`, `qwen4_*.py`, `ai_evals.py`, `telemetry.py`, `hub_store.py`, `generative_cards.py`, `smart_router.py`, `push_notify.py`, `provider_keys.py`, `usage_stats.py`, and `osc7501.py` runnable with Python stdlib alone (`dependencies = []`).
- **Zero raw CJK in `ai_assistant.py`**: Never write literal CJK or full-width characters inside `src/ai_hub/ai_assistant.py`; use `\uXXXX` escape sequences (enforced by `test_ai_assistant_contains_no_chinese_characters`).
- **Instruction file parity**: Keep `GEMINI.md` and `CLAUDE.md` under 10,000 characters and identical from line 2 onward (enforced by `ai_evals.py`).
- **Herdr OSC 7501**: Route status reporting through `osc7501.py` (base64 UTF-8 `msg`, decoded <= 2048 bytes).
- **Security red lines**: Never commit or echo `.env`, `~/.config/ai-assistant/env`, OAuth tokens, or API keys; never proxy CLI OAuth (run all agents directly via official CLIs/APIs); never run `git push` unless explicitly asked.
