/**
 * Guardrails + Smart RTK Extension
 *
 * 1. Blocks reading/writing sensitive credential files (auth.json, ai-assistant/env, etc.)
 *    and blocks accidental edits to .env or .git internals.
 * 2. Enforces Gentoo host-Python uv sync/venv flags only when /etc/gentoo-release exists.
 * 3. Guards high-risk bash commands (git push, rm -rf, sudo, chmod/chown 777) with an
 *    interactive permission prompt in TUI mode (emitting OSC 7501 blocked kind=permission)
 *    and hard-blocks in non-interactive mode. Pass `--dangerously-skip-permissions`
 *    (or `PI_DANGEROUSLY_SKIP_PERMISSIONS=1`) to bypass these high-risk bash prompts
 *    while keeping secret-file, `.env`/`.git`, `--no-verify`, and Gentoo `uv` guardrails.
 * 4. Transparently routes eligible single-command read/test bash invocations through `rtk`
 *    (Rust Token Killer) when installed, falling back cleanly if absent.
 */

import { accessSync, constants, existsSync } from "node:fs";
import { homedir } from "node:os";
import { basename, delimiter, join, resolve, sep } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

function isExecutable(filePath: string): boolean {
	try {
		accessSync(filePath, constants.X_OK);
		return true;
	} catch {
		return false;
	}
}

function findExecutable(name: string): string | null {
	const home = homedir();
	const envDirs = (process.env.PATH ?? "").split(delimiter).filter(Boolean);
	const extraDirs = [
		join(home, ".local", "bin"),
		join(home, ".nix-profile", "bin"),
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
		if (isExecutable(candidate)) return candidate;
	}
	return null;
}

function expandPath(rawPath: string, cwd: string): string {
	const trimmed = rawPath.trim();
	if (trimmed === "~") return homedir();
	if (trimmed.startsWith("~/")) return resolve(homedir(), trimmed.slice(2));
	return resolve(cwd, trimmed);
}

const SAFE_ENV_BASENAMES = new Set([".env.example", ".env.sample", ".env.template"]);

const HIGH_RISK_BASH_PATTERNS: ReadonlyArray<{ pattern: RegExp; label: string }> = [
	{ pattern: /\bgit\s+push\b/, label: "git push requires explicit approval" },
	{ pattern: /\brm\s+(-[a-zA-Z]*r[a-zA-Z]*f|--recursive)\b/, label: "recursive rm" },
	{ pattern: /\bsudo\b/, label: "sudo command" },
	{ pattern: /\b(chmod|chown)\b.*\b777\b/, label: "chmod/chown 777" },
];

const NO_VERIFY_PATTERN = /\bgit\s+(commit|push)\b[^\n]*--no-verify\b/;
const GENTOO_UV_PATTERN = /\buv\s+(sync|venv)\b/;

const COMPLEX_SHELL_CHARS = /[\n;|&><`$]/;
const RTK_ELIGIBLE_PATTERN =
	/^(git\s+(status|diff|log|show|branch)\b|pytest\b|cargo\s+(test|check|clippy|build)\b|flutter\s+(test|analyze)\b|gh\s+(pr|issue|run)\b)/;

export default function guardrailsRtkExtension(pi: ExtensionAPI): void {
	const home = homedir();
	const isGentoo = process.platform === "linux" && existsSync("/etc/gentoo-release");
	const rtkBin = process.env.PI_DISABLE_RTK === "1" ? null : findExecutable("rtk");

	pi.registerFlag("dangerously-skip-permissions", {
		description: "Skip high-risk bash permission prompts (secret-file guardrails still apply)",
		type: "boolean",
		default: false,
	});

	function shouldSkipPermissions(): boolean {
		return (
			pi.getFlag("dangerously-skip-permissions") === true ||
			process.env.PI_DANGEROUSLY_SKIP_PERMISSIONS === "1"
		);
	}

	pi.on("session_start", async (_event, ctx) => {
		if (!ctx.hasUI) return;
		ctx.ui.setStatus(
			"guardrails",
			shouldSkipPermissions() ? ctx.ui.theme.fg("warning", "skip-perms") : undefined,
		);
	});

	const secretFiles = new Set([
		resolve(home, ".pi", "agent", "auth.json"),
		resolve(home, ".pi", "agent", "mcp-auth.json"),
		resolve(home, ".config", "ai-assistant", "env"),
		resolve(home, ".claude", ".credentials.json"),
		resolve(home, ".codex", "auth.json"),
	]);

	pi.on("tool_call", async (event, ctx) => {
		if (event.toolName === "read" || event.toolName === "write" || event.toolName === "edit") {
			const rawPath = String(event.input.path ?? "");
			if (!rawPath) return undefined;
			const resolvedPath = expandPath(rawPath, ctx.cwd);

			if (secretFiles.has(resolvedPath)) {
				return {
					block: true,
					reason: `Protected credential file cannot be accessed: ${rawPath}`,
				};
			}

			if (event.toolName === "write" || event.toolName === "edit") {
				const base = basename(resolvedPath);
				if ((base === ".env" || base.startsWith(".env.")) && !SAFE_ENV_BASENAMES.has(base)) {
					return {
						block: true,
						reason: `Protected environment file cannot be modified: ${rawPath}`,
					};
				}

				const gitMarker = `${sep}.git${sep}`;
				if (resolvedPath.includes(gitMarker) && base !== "COMMIT_EDITMSG") {
					return {
						block: true,
						reason: `Refusing direct write/edit inside .git directory: ${rawPath}`,
					};
				}
			}
			return undefined;
		}

		if (event.toolName !== "bash") return undefined;

		const cmd = String(event.input.command ?? "");
		const trimmed = cmd.trim();
		if (!trimmed) return undefined;

		if (NO_VERIFY_PATTERN.test(trimmed)) {
			return {
				block: true,
				reason: "Red line: --no-verify is prohibited; fix hook/lint issues instead of bypassing them.",
			};
		}

		if (isGentoo && GENTOO_UV_PATTERN.test(trimmed) && !/--no-python-downloads\b/.test(trimmed)) {
			return {
				block: true,
				reason:
					"Gentoo host Python rule: pass --python /usr/bin/python3 --no-python-downloads to uv sync/venv so glibc loads /usr/lib64/libcuda.so.1.",
			};
		}

		const matchedRisk = HIGH_RISK_BASH_PATTERNS.find(({ pattern }) => pattern.test(trimmed));
		if (matchedRisk && !shouldSkipPermissions()) {
			if (!ctx.hasUI || ctx.mode !== "tui") {
				return {
					block: true,
					reason: `Blocked high-risk command (${matchedRisk.label}) in non-interactive mode.`,
				};
			}
			const choice = await ctx.ui.select(
				`High-risk command (${matchedRisk.label}):\n\n  ${trimmed}\n\nAllow?`,
				["Block", "Allow once"],
				{ blockedKind: "permission" },
			);
			if (choice !== "Allow once") {
				return {
					block: true,
					reason: `Blocked by user (${matchedRisk.label}).`,
				};
			}
		}

		if (
			rtkBin &&
			!trimmed.startsWith("rtk ") &&
			!trimmed.startsWith(`${rtkBin} `) &&
			!COMPLEX_SHELL_CHARS.test(trimmed) &&
			RTK_ELIGIBLE_PATTERN.test(trimmed)
		) {
			event.input.command = `${rtkBin} ${trimmed}`;
		}

		return undefined;
	});
}
