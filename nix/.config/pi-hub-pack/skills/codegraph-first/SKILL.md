---
name: codegraph-first
description: Navigate and inspect CodeGraph-indexed repositories efficiently using CodeGraph MCP or CLI before falling back to grep/find/read. Use whenever a repository contains a .codegraph/ directory.
---

# CodeGraph-First Navigation

When working in a repository with a `.codegraph/` directory at its root, always query CodeGraph before falling back to `grep`, `find`, or manual full-file `read` calls.

## Procedure

1. **Detect index**: Check for `.codegraph/` at the repository root. If absent, skip CodeGraph completely (never index without user approval).
2. **Explore architecture & call paths**:
   - Prefer MCP tool `mcp__codegraph__codegraph_explore` (or CLI `codegraph explore "<symbols or question>"`) to fetch verbatim source plus call graph relationships in one round-trip.
   - Treat verbatim source blocks returned by CodeGraph as already read — do not re-read the same lines with `read`.
3. **Inspect single symbols or files**:
   - Use `mcp__codegraph__codegraph_node` (or `codegraph node <symbol-or-file>`) for callers, callees, and line-numbered source.
4. **Immediate fallback for non-indexed files**:
   - CodeGraph indexes source code, not configs/docs. When inspecting `.nix`, `.toml`, `.yaml`, `.yml`, `.json`, `.md`, or shell templates, go straight to `read` / `grep` without retrying CodeGraph.
