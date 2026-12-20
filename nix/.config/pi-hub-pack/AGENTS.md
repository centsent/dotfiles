# Global Pi Engineering Guidelines

## CodeGraph First

In repositories indexed by CodeGraph (a `.codegraph/` directory exists at the repo root), use CodeGraph BEFORE `grep`/`find` or reading source files:

- **MCP tools** (preferred when connected): `mcp__codegraph__codegraph_explore` returns verbatim source + call paths in one call; `mcp__codegraph__codegraph_node` returns one symbol's source + callers or a line-numbered file.
- **CLI fallback**: `codegraph explore "<symbol names or question>"` and `codegraph node <symbol-or-file>`.
- **Non-indexed files**: Configs and docs (`.nix`, `.toml`, `.yaml`, `.yml`, `.json`, `.md`) are not parsed by CodeGraph — read them directly.

If there is no `.codegraph/` directory, skip CodeGraph entirely.

## Development Workflow & Quality

- **Study before editing**: Inspect existing conventions, module boundaries, and tests before modifying code.
- **Incremental verified changes**: Prefer small, clear, boring solutions over premature abstractions; keep functions focused and explicit.
- **Verify every change**: Run the project's test suite, linter, or type-checker after edits and include tests for new or fixed behavior. Never disable tests to make a build pass.
- **Stop after 3 failed attempts**: If an approach fails 3 times, stop, summarize what failed and why, and reassess fundamentals or ask the user before trying another patch.

## Platform Rules

- **Gentoo Linux (`/etc/gentoo-release`)**: Always pass `--python /usr/bin/python3 --no-python-downloads` to `uv sync` and `uv venv` so host glibc loads `/usr/lib64/libcuda.so.1` cleanly.
- **Cross-machine portability**: Never hardcode `/home/gentty` in scripts or extensions that run on both Linux and macOS; resolve paths from `$HOME` / `os.homedir()` or environment overrides.

## Security & Git Red Lines

- **Never run `git push`** unless explicitly instructed by the user.
- **Never use `--no-verify`** to bypass commit or pre-push hooks.
- **Never read, echo, log, or commit secrets**: `.env`, `~/.config/ai-assistant/env`, `~/.pi/agent/auth.json`, `~/.pi/agent/mcp-auth.json`, OAuth tokens, or API keys.
- **Never proxy CLI OAuth**: All coding agents (`agy`, `claude`, `codex`, `gemini`, `pi`) run directly via their official CLIs or official vendor APIs.
