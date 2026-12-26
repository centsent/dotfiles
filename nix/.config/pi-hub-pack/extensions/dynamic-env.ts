/**
 * Dynamic Environment Extension (Cross-Machine MCP + Local Qwen4)
 *
 * Registers MCP servers and local llama.cpp providers only when their binaries
 * and paths exist on the current host, avoiding startup warnings across Gentoo,
 * macOS (@imac), and lightweight machines.
 *
 * - `codegraph` MCP is registered with `exposure: "direct"` only when a
 *   `.codegraph/` directory exists in cwd or an ancestor up to the git root,
 *   and `exposure: "deferred"` otherwise to avoid startup wait/prompt overhead.
 * - `local-qwen4` is skipped when `LLAMA_BASE_URL` is configured (so Pi's
 *   built-in `builtin:llama.cpp` router handles local models with automatic
 *   `chat_template_caps` and `llama-cpp-classify`), unless `LLAMA_QWEN4_URL`
 *   is explicitly set.
 *
 * Explicit entries in ~/.pi/agent/mcp.json always take precedence over servers
 * registered here. Set AI_HUB_PI_DISABLE_DYNAMIC_MCP=1 to skip dynamic MCPs.
 */

import { accessSync, constants, existsSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { delimiter, dirname, join, resolve } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

function isExecutable(filePath: string): boolean {
	try {
		accessSync(filePath, constants.X_OK);
		return true;
	} catch {
		return false;
	}
}

function isDirectory(dirPath: string): boolean {
	try {
		return statSync(dirPath).isDirectory();
	} catch {
		return false;
	}
}

/**
 * Walk upward from `startDir` up to (and including) the enclosing git root
 * looking for a `.codegraph/` directory.
 */
export function hasCodeGraphIndex(startDir: string): boolean {
	let current = resolve(startDir);
	while (true) {
		if (isDirectory(join(current, ".codegraph"))) {
			return true;
		}
		// Stop at git root (.git can be a directory in normal repos or a file in worktrees).
		if (existsSync(join(current, ".git"))) {
			return false;
		}
		const parent = dirname(current);
		if (parent === current) {
			return false;
		}
		current = parent;
	}
}

function findExecutable(name: string): string | null {
	const home = homedir();
	const envDirs = (process.env.PATH ?? "").split(delimiter).filter(Boolean);
	const extraDirs = [
		join(home, ".local", "bin"),
		join(home, ".nix-profile", "bin"),
		join(home, ".bun", "bin"),
		join(home, ".cargo", "bin"),
		"/opt/homebrew/bin",
		"/opt/local/bin",
		"/usr/local/bin",
		"/usr/bin",
	];
	const seen = new Set<string>();
	for (const dir of [...envDirs, ...extraDirs]) {
		if (!dir || seen.has(dir)) continue;
		seen.add(dir);
		const candidate = join(dir, name);
		if (isExecutable(candidate)) {
			return candidate;
		}
	}
	return null;
}

export default function dynamicEnvExtension(pi: ExtensionAPI): void {
	const home = homedir();

	if (process.env.AI_HUB_PI_DISABLE_DYNAMIC_MCP !== "1") {
		const codegraphBin = findExecutable("codegraph");
		if (codegraphBin) {
			let registeredDirect = hasCodeGraphIndex(process.cwd());
			const registerCodegraph = (direct: boolean): void => {
				pi.registerMcpServer("codegraph", {
					command: codegraphBin,
					args: ["serve", "--mcp"],
					exposure: direct ? "direct" : "deferred",
					description: "Semantic code graph symbol and call-path explorer for repos with .codegraph/",
				});
			};
			registerCodegraph(registeredDirect);

			if (typeof pi.on === "function") {
				pi.on("session_start", async (_event, ctx) => {
					const sessionDirect = hasCodeGraphIndex(ctx.cwd);
					if (sessionDirect !== registeredDirect) {
						registeredDirect = sessionDirect;
						registerCodegraph(sessionDirect);
					}
				});
			}
		}

		const vaultDir =
			process.env.OBSIDIAN_VAULT_PATH?.trim() || join(home, "workspace", "obsidian", "obsidian-mining");
		const obsidianMcpBin = findExecutable("qwen4-obsidian-mcp");
		if (obsidianMcpBin && existsSync(vaultDir)) {
			pi.registerMcpServer("qwen4-obsidian", {
				command: obsidianMcpBin,
				args: ["--mcp", "--vault", vaultDir],
				env: { OBSIDIAN_VAULT_PATH: vaultDir },
				exposure: "codemode",
				description: "FTS5/CJK Obsidian Vault search, note reader, and knowledge organizer",
			});
		}

		const webMcpBin = findExecutable("qwen4-web-mcp");
		if (webMcpBin) {
			pi.registerMcpServer("qwen4-web", {
				command: webMcpBin,
				args: ["--mcp"],
				exposure: "deferred",
				description: "SSRF-safe web search, webpage reader, and X/Twitter syndication extractor",
			});
		}
	}

	const llamaBaseUrl = process.env.LLAMA_BASE_URL?.trim();
	const qwenUrl = process.env.LLAMA_QWEN4_URL?.trim();
	const qwenModelDir = join(home, ".local", "share", "llama-models", "Qwen4-35B-A3B-UD-IQ4_XS");
	const shouldRegisterLocalQwen4 = Boolean(qwenUrl) || (!llamaBaseUrl && existsSync(qwenModelDir));

	if (shouldRegisterLocalQwen4) {
		pi.registerProvider("local-qwen4", {
			name: "Local Qwen4 (llama.cpp)",
			baseUrl: qwenUrl || "http://127.0.0.1:8081/v1",
			apiKey: process.env.LLAMA_QWEN4_API_KEY?.trim() || "local-no-key",
			api: "openai-completions",
			models: [
				{
					type: "chat",
					id: "qwen4-35b-a3b",
					name: "Qwen4 35B-A3B (Local RTX)",
					label: "Local RTX",
					rank: 50,
					reasoning: true,
					input: ["text"],
					cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
					contextWindow: 32768,
					maxTokens: 8192,
					samplingParamsByThinkingLevel: {
						off: { temperature: 0.7, top_p: 0.8, top_k: 20, presence_penalty: 1.5 },
						minimal: { temperature: 0.6, top_p: 0.95, top_k: 20, min_p: 0.0 },
						low: { temperature: 0.6, top_p: 0.95, top_k: 20, min_p: 0.0 },
						medium: { temperature: 0.6, top_p: 0.95, top_k: 20, min_p: 0.0 },
						high: { temperature: 0.6, top_p: 0.95, top_k: 20, min_p: 0.0 },
						xhigh: { temperature: 0.6, top_p: 0.95, top_k: 20, min_p: 0.0 },
					},
					compat: {
						supportsStore: false,
						supportsUsageInStreaming: true,
						supportsStrictMode: false,
						maxTokensField: "max_tokens",
						thinkingFormat: "qwen-chat-template",
						thinkingTokenBudgetField: "thinking_budget_tokens",
					},
				},
			],
		});
	}
}
