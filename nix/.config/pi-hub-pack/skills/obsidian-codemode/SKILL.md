---
name: obsidian-codemode
description: Search, filter, and synthesize bilingual (Traditional Chinese, Cantonese, English) Obsidian Vault notes efficiently using the qwen4-obsidian MCP server inside Pi codemode scripts. Use when answering personal knowledge questions or auditing Vault notes.
---

# Obsidian Vault Retrieval via Pi Codemode

The `qwen4-obsidian` MCP server is exposed with `exposure: "codemode"` so its schema does not inflate the permanent system prompt and multi-note lookups can be filtered before entering conversation context.

## Procedure

1. **Inspect available tools in codemode**:
   Call `api("qwen4-obsidian")` inside a `codemode` script to discover the exact tool signatures (`tools.mcp__qwen4_obsidian__*`).
2. **Batch search and reduce in JS**:
   - Run bilingual queries (English + Traditional Chinese / Cantonese terms when relevant) in one `codemode` execution.
   - Deduplicate note paths, read only the top relevant excerpts, and return a compact JSON or Markdown summary with exact Vault relative file paths.
3. **Cite and respect privacy**:
   - Always cite the exact Vault note path(s) behind each claim.
   - Never expose Vault contents to external web tools or unrelated repositories unless the user explicitly asks.
