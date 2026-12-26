/**
 * Guardrails + Smart RTK Extension
 *
 * 1. Blocks reading/writing sensitive credential files (auth.json, mcp-auth.json,
 *    ai-assistant/env, .credentials.json, .codex/auth.json) with symlink
 *    canonicalization, and blocks accidental edits to .env or .git internals.
 * 2. Blocks bash secret leakage: protected credential/.env file references and
 *    raw `env` / `printenv` / bare `set` dumps (while allowing `rtk env` and
 *    safe `env VAR=val cmd` prefixes).
 * 3. Enforces `--no-verify` ban and Gentoo host-Python `uv sync/venv` flags
 *    when `/etc/gentoo-release` exists.
 * 4. Guards high-risk bash commands (`git push`, recursive+force `rm` in any
 *    flag order, `sudo`, `chmod`/`chown` 777, `git reset --hard`, `git clean -f`,
 *    `dd if=`, `mkfs`, `curl`/`wget ... | (ba|z)?sh`) with an interactive TUI
 *    permission prompt (OSC 7501 `blockedKind: "permission"`) and hard-blocks
 *    in non-interactive mode. Pass `--dangerously-skip-permissions` (or
 *    `PI_DANGEROUSLY_SKIP_PERMISSIONS=1`) to bypass high-risk bash prompts while
 *    keeping secret-file, env-dump, `.env`/`.git`, `--no-verify`, and Gentoo
 *    `uv` guardrails ALWAYS enforced.
 * 5. Transparently rewrites eligible bash invocations via `rtk rewrite` (single
 *    source of truth) when `rtk` is installed, falling back cleanly on error or
 *    unsupported commands. Set `PI_DISABLE_RTK=1` to disable rewriting.
 */

import { spawnSync } from "node:child_process";
import { accessSync, constants, existsSync, lstatSync, readlinkSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { basename, delimiter, dirname, join, resolve, sep } from "node:path";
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

/**
 * Canonicalize a filesystem path via realpathSync, resolving symlinked
 * ancestors even when the target does not exist yet and following dangling
 * symlinks safely (bounded to prevent symlink loops).
 */
export function canonicalizePath(targetPath: string, depth = 0): string {
	const resolved = resolve(targetPath);
	if (depth > 16) return resolved;

	try {
		return realpathSync(resolved);
	} catch {
		// Fall through to dangling-symlink / missing-target resolution.
	}

	// Handle a dangling symlink at the target path itself.
	try {
		if (lstatSync(resolved).isSymbolicLink()) {
			const linkTarget = readlinkSync(resolved);
			const nextTarget = resolve(dirname(resolved), linkTarget);
			return canonicalizePath(nextTarget, depth + 1);
		}
	} catch {
		// Target does not exist; walk up to canonicalize the nearest existing ancestor.
	}

	const missingParts: string[] = [];
	let current = resolved;
	while (true) {
		try {
			const realAncestor = realpathSync(current);
			return missingParts.length > 0 ? join(realAncestor, ...missingParts.reverse()) : realAncestor;
		} catch {
			try {
				if (lstatSync(current).isSymbolicLink()) {
					const linkTarget = readlinkSync(current);
					const nextTarget = resolve(dirname(current), linkTarget);
					const joined = missingParts.length > 0 ? join(nextTarget, ...missingParts.reverse()) : nextTarget;
					return canonicalizePath(joined, depth + 1);
				}
			} catch {
				// Not an existing path or symlink; keep walking up.
			}
			const parent = dirname(current);
			if (parent === current) {
				return resolved;
			}
			missingParts.push(basename(current));
			current = parent;
		}
	}
}

export function expandPath(rawPath: string, cwd: string): string {
	const trimmed = rawPath.trim();
	if (trimmed === "~") return canonicalizePath(homedir());
	if (trimmed.startsWith("~/")) return canonicalizePath(resolve(homedir(), trimmed.slice(2)));
	return canonicalizePath(resolve(cwd, trimmed));
}

const SAFE_ENV_BASENAMES = new Set([".env.example", ".env.sample", ".env.template"]);

const NO_VERIFY_PATTERN = /\bgit\s+(?:-[A-Za-z]\s+\S+\s+)*(commit|push)\b[^\n]*--no-verify\b/;
const GENTOO_UV_PATTERN = /\buv\s+(sync|venv)\b/;

const CREDENTIAL_FILE_REF_PATTERN =
	/(?:^|[\s"'=:/\\({<])(mcp-auth\.json|auth\.json|\.credentials\.json|ai-assistant[\\/]env)(?=$|[\s"'`;|&><)}\],])/;
const DOT_ENV_REF_PATTERN = /(?:^|[\s"'=:/\\({<])(\.env(?:\.[A-Za-z0-9._-]+)?)(?=$|[\s"'`;|&><)}\],])/g;
const PROC_ENVIRON_PATTERN = /\/proc\/[^\s"'`;|&><)]+\/environ\b/;

const ENV_ASSIGNMENT_RE = /^[A-Za-z_][A-Za-z0-9_]*=/;
const SHELL_WRAPPERS = new Set(["command", "builtin", "exec", "nohup", "time", "sudo"]);
const SHELL_NAMES = new Set(["sh", "bash", "zsh", "dash", "ash", "ksh"]);
const ENV_OPTS_WITH_ARG = new Set([
	"-u",
	"--unset",
	"-C",
	"--chdir",
	"-S",
	"--split-string",
	"-a",
	"--argv0",
]);

function splitSimpleWords(text: string): string[] {
	const words: string[] = [];
	let cur = "";
	let quote: "'" | '"' | null = null;
	for (let i = 0; i < text.length; i++) {
		const ch = text[i];
		if (quote === "'") {
			if (ch === "'") quote = null;
			else cur += ch;
			continue;
		}
		if (quote === '"') {
			if (ch === "\\" && i + 1 < text.length) {
				cur += text[++i];
			} else if (ch === '"') {
				quote = null;
			} else {
				cur += ch;
			}
			continue;
		}
		if (ch === "'" || ch === '"') {
			quote = ch;
		} else if (ch === "\\" && i + 1 < text.length) {
			cur += text[++i];
		} else if (/\s/.test(ch)) {
			if (cur.length > 0) {
				words.push(cur);
				cur = "";
			}
		} else {
			cur += ch;
		}
	}
	if (cur.length > 0) words.push(cur);
	return words;
}

type Pipeline = string[][];

/**
 * Quote-aware shell splitter producing pipelines (lists of piped command word arrays),
 * recursively descending into `$(...)` and backtick command substitutions (outside single quotes).
 */
function parseShellPipelines(command: string, depth = 0): Pipeline[] {
	if (depth > 4) return [];
	const pipelines: Pipeline[] = [];
	let currentPipeline: string[][] = [];
	let currentStage: string[] = [];
	let currentWord = "";
	let hasWord = false;
	let quote: "'" | '"' | null = null;

	const flushWord = (): void => {
		if (hasWord) {
			currentStage.push(currentWord);
			currentWord = "";
			hasWord = false;
		}
	};

	const flushStage = (): void => {
		flushWord();
		if (currentStage.length > 0) {
			currentPipeline.push(currentStage);
			currentStage = [];
		}
	};

	const flushPipeline = (): void => {
		flushStage();
		if (currentPipeline.length > 0) {
			pipelines.push(currentPipeline);
			currentPipeline = [];
		}
	};

	const extractSubshell = (startIndex: number): number => {
		// startIndex points at '(' of "$("
		let parenDepth = 1;
		let subQuote: "'" | '"' | null = null;
		let j = startIndex + 1;
		for (; j < command.length; j++) {
			const c = command[j];
			if (subQuote === "'") {
				if (c === "'") subQuote = null;
				continue;
			}
			if (subQuote === '"') {
				if (c === "\\") {
					j++;
				} else if (c === '"') {
					subQuote = null;
				}
				continue;
			}
			if (c === "\\") {
				j++;
			} else if (c === "'" || c === '"') {
				subQuote = c;
			} else if (c === "(") {
				parenDepth++;
			} else if (c === ")") {
				parenDepth--;
				if (parenDepth === 0) break;
			}
		}
		const inner = command.slice(startIndex + 1, j);
		pipelines.push(...parseShellPipelines(inner, depth + 1));
		return j;
	};

	const extractBacktick = (startIndex: number): number => {
		let j = startIndex + 1;
		for (; j < command.length; j++) {
			if (command[j] === "\\") {
				j++;
			} else if (command[j] === "`") {
				break;
			}
		}
		const inner = command.slice(startIndex + 1, j);
		pipelines.push(...parseShellPipelines(inner, depth + 1));
		return j;
	};

	for (let i = 0; i < command.length; i++) {
		const ch = command[i];

		if (quote === "'") {
			if (ch === "'") {
				quote = null;
			} else {
				currentWord += ch;
				hasWord = true;
			}
			continue;
		}

		if (quote === '"') {
			if (ch === "\\" && i + 1 < command.length) {
				currentWord += command[++i];
				hasWord = true;
			} else if (ch === '"') {
				quote = null;
			} else if (ch === "$" && command[i + 1] === "(") {
				const end = extractSubshell(i + 1);
				currentWord += command.slice(i, end + 1);
				hasWord = true;
				i = end;
			} else if (ch === "`") {
				const end = extractBacktick(i);
				currentWord += command.slice(i, end + 1);
				hasWord = true;
				i = end;
			} else {
				currentWord += ch;
				hasWord = true;
			}
			continue;
		}

		// Unquoted
		if (ch === "'" || ch === '"') {
			quote = ch;
			hasWord = true;
		} else if (ch === "\\" && i + 1 < command.length) {
			currentWord += command[++i];
			hasWord = true;
		} else if (ch === "$" && command[i + 1] === "(") {
			const end = extractSubshell(i + 1);
			currentWord += command.slice(i, end + 1);
			hasWord = true;
			i = end;
		} else if (ch === "`") {
			const end = extractBacktick(i);
			currentWord += command.slice(i, end + 1);
			hasWord = true;
			i = end;
		} else if (ch === "|") {
			if (command[i + 1] === "|") {
				flushPipeline();
				i++;
			} else {
				flushStage();
			}
		} else if (ch === "&") {
			if (command[i + 1] === "&") {
				flushPipeline();
				i++;
			} else {
				// Keep redirections like 2>&1 intact; treat standalone '&' as command separator.
				const prev = i > 0 ? command[i - 1] : "";
				if (prev === ">" || prev === "<") {
					currentWord += ch;
					hasWord = true;
				} else {
					flushPipeline();
				}
			}
		} else if (ch === ";" || ch === "\n" || ch === "(" || ch === ")") {
			flushPipeline();
		} else if (/\s/.test(ch)) {
			flushWord();
		} else {
			currentWord += ch;
			hasWord = true;
		}
	}

	flushPipeline();

	// Also inspect scripts passed to `sh -c "..."` / `bash -c "..."`
	const expanded: Pipeline[] = [];
	for (const pipeline of pipelines) {
		expanded.push(pipeline);
		for (const stage of pipeline) {
			const unwrapped = unwrapStage(stage, false);
			if (!unwrapped || unwrapped.length < 3) continue;
			const cmdName = basename(unwrapped[0]);
			if (!SHELL_NAMES.has(cmdName)) continue;
			for (let k = 1; k < unwrapped.length - 1; k++) {
				const arg = unwrapped[k];
				if (arg === "--") break;
				if (arg === "-c" || /^-[A-Za-z]*c[A-Za-z]*$/.test(arg)) {
					expanded.push(...parseShellPipelines(unwrapped[k + 1], depth + 1));
					break;
				}
			}
		}
	}
	return expanded;
}

/**
 * Strip leading VAR=val assignments, shell wrappers (`command`, `exec`, etc.),
 * and optionally `sudo` / `env [opts] [VAR=val...]` prefixes to find the actual
 * invoked command and its arguments. Returns null if `env` has NO command (an env dump).
 */
function unwrapStage(rawTokens: string[], stripEnvPrefix: boolean): string[] | null {
	let tokens = [...rawTokens];
	// Strip leading VAR=val assignments
	while (tokens.length > 0 && ENV_ASSIGNMENT_RE.test(tokens[0])) {
		tokens.shift();
	}
	if (tokens.length === 0) return [];

	let guard = 0;
	while (tokens.length > 0 && guard++ < 8) {
		const cmdName = basename(tokens[0]);

		if (SHELL_WRAPPERS.has(cmdName)) {
			// For sudo/command/exec/time, skip wrapper flags before the inner command
			let idx = 1;
			while (idx < tokens.length && tokens[idx].startsWith("-")) {
				if (cmdName === "sudo" && (tokens[idx] === "-u" || tokens[idx] === "-g" || tokens[idx] === "-C")) {
					idx += 2;
				} else {
					idx += 1;
				}
			}
			tokens = tokens.slice(idx);
			while (tokens.length > 0 && ENV_ASSIGNMENT_RE.test(tokens[0])) {
				tokens.shift();
			}
			continue;
		}

		if (stripEnvPrefix && cmdName === "env") {
			let idx = 1;
			let endOpts = false;
			while (idx < tokens.length) {
				const tok = tokens[idx];
				if (!endOpts && tok === "--") {
					endOpts = true;
					idx++;
					continue;
				}
				if (!endOpts && ENV_OPTS_WITH_ARG.has(tok)) {
					if (tok === "-S" || tok === "--split-string") {
						const splitArg = tokens[idx + 1] ?? "";
						const spliced = splitSimpleWords(splitArg);
						tokens = [...spliced, ...tokens.slice(idx + 2)];
						idx = 0;
						continue;
					}
					idx += 2;
					continue;
				}
				if (!endOpts && tok.startsWith("-")) {
					idx++;
					continue;
				}
				if (ENV_ASSIGNMENT_RE.test(tok)) {
					idx++;
					continue;
				}
				break;
			}
			if (idx >= tokens.length) {
				// Bare `env` or `env [flags] [VAR=val]` with no command -> dumps environment!
				return null;
			}
			tokens = tokens.slice(idx);
			continue;
		}

		break;
	}

	return tokens;
}

function getGitSubcommand(tokens: string[]): { subcommand: string; args: string[] } | null {
	let idx = 1;
	while (idx < tokens.length) {
		const tok = tokens[idx];
		if (tok === "-C" || tok === "-c" || tok === "--git-dir" || tok === "--work-tree" || tok === "--namespace") {
			idx += 2;
			continue;
		}
		if (tok.startsWith("-")) {
			idx++;
			continue;
		}
		return { subcommand: tok, args: tokens.slice(idx + 1) };
	}
	return null;
}

function pathExistsOrIsSymlink(filePath: string): boolean {
	try {
		lstatSync(filePath);
		return true;
	} catch {
		return false;
	}
}

function checkBashSecretLeak(
	trimmed: string,
	pipelines: Pipeline[],
	cwd: string,
	secretFiles: Set<string>,
): string | null {
	const credMatch = CREDENTIAL_FILE_REF_PATTERN.exec(trimmed);
	if (credMatch) {
		return `Protected credential file cannot be accessed from bash: ${credMatch[1]}`;
	}

	for (const match of trimmed.matchAll(DOT_ENV_REF_PATTERN)) {
		const envName = match[1];
		if (!SAFE_ENV_BASENAMES.has(envName)) {
			return `Protected environment file cannot be accessed from bash: ${envName}`;
		}
	}

	if (PROC_ENVIRON_PATTERN.test(trimmed)) {
		return "Reading /proc/*/environ is prohibited (exposes environment secrets).";
	}

	// Defense-in-depth: check if any path-like token in bash resolves (via symlink) to a secret or .env file.
	for (const pipeline of pipelines) {
		for (const stage of pipeline) {
			for (const rawTok of stage) {
				if (!rawTok || rawTok.length > 512 || rawTok.includes("://")) continue;
				const candidate = rawTok.startsWith("<") || rawTok.startsWith(">") ? rawTok.replace(/^[<>]+/, "") : rawTok;
				if (!candidate || candidate.startsWith("-")) continue;
				const eqIdx = candidate.indexOf("=");
				const pathArg =
					eqIdx > 0 && ENV_ASSIGNMENT_RE.test(candidate.slice(0, eqIdx + 1))
						? candidate.slice(eqIdx + 1)
						: candidate;
				if (!pathArg) continue;
				// Only stat tokens that look like paths or exist (including dangling symlinks) in cwd.
				const looksLikePath = pathArg.includes("/") || pathArg.startsWith("~") || pathArg.startsWith(".");
				if (!looksLikePath && !pathExistsOrIsSymlink(resolve(cwd, pathArg))) continue;
				const canonical = expandPath(pathArg, cwd);
				if (secretFiles.has(canonical) || CREDENTIAL_FILE_REF_PATTERN.test(canonical)) {
					return `Protected credential file cannot be accessed from bash: ${pathArg}`;
				}
				const canonicalBase = basename(canonical);
				if (
					(canonicalBase === ".env" || canonicalBase.startsWith(".env.")) &&
					!SAFE_ENV_BASENAMES.has(canonicalBase)
				) {
					return `Protected environment file cannot be accessed from bash: ${pathArg}`;
				}
			}
		}
	}

	return null;
}

function checkRawEnvDump(pipelines: Pipeline[]): string | null {
	for (const pipeline of pipelines) {
		for (const stage of pipeline) {
			const unwrapped = unwrapStage(stage, true);
			if (unwrapped === null) {
				return "Raw `env` output is blocked to prevent secret leakage (use `rtk env` or `env VAR=val <cmd>`).";
			}
			if (unwrapped.length === 0) continue;
			const cmdName = basename(unwrapped[0]);
			if (cmdName === "printenv") {
				return "Raw `printenv` is blocked to prevent secret leakage (use `rtk env`).";
			}
			if (cmdName === "set" && unwrapped.length === 1) {
				return "Bare `set` is blocked to prevent environment secret leakage.";
			}
			if (cmdName === "export" && (unwrapped.length === 1 || unwrapped.every((t, i) => i === 0 || t === "-p"))) {
				return "Bare `export` / `export -p` is blocked to prevent environment secret leakage.";
			}
		}
	}
	return null;
}

function isRecursiveForceRm(tokens: string[]): boolean {
	if (tokens.length === 0 || basename(tokens[0]) !== "rm") return false;
	let hasShortOrLongRecursive = false;
	let hasLongRecursive = false;
	let hasForce = false;
	for (let i = 1; i < tokens.length; i++) {
		const tok = tokens[i];
		if (tok === "--") break;
		if (tok === "--recursive") {
			hasLongRecursive = true;
			hasShortOrLongRecursive = true;
		} else if (tok === "--force") {
			hasForce = true;
		} else if (tok.startsWith("-") && !tok.startsWith("--") && tok.length > 1) {
			const flags = tok.slice(1);
			if (flags.includes("r") || flags.includes("R")) hasShortOrLongRecursive = true;
			if (flags.includes("f")) hasForce = true;
		}
	}
	return hasLongRecursive || (hasShortOrLongRecursive && hasForce);
}

function hasSudoCommand(rawTokens: string[]): boolean {
	let idx = 0;
	while (idx < rawTokens.length && ENV_ASSIGNMENT_RE.test(rawTokens[idx])) {
		idx++;
	}
	if (idx >= rawTokens.length) return false;
	const first = basename(rawTokens[idx]);
	if (first === "sudo") return true;
	if (first === "env") {
		let j = idx + 1;
		while (j < rawTokens.length) {
			const tok = rawTokens[j];
			if (tok === "--") {
				j++;
				break;
			}
			if (ENV_OPTS_WITH_ARG.has(tok)) {
				j += 2;
				continue;
			}
			if (tok.startsWith("-") || ENV_ASSIGNMENT_RE.test(tok)) {
				j++;
				continue;
			}
			break;
		}
		if (j < rawTokens.length && basename(rawTokens[j]) === "sudo") return true;
	}
	if (first === "xargs") {
		let j = idx + 1;
		while (j < rawTokens.length && rawTokens[j].startsWith("-")) {
			j++;
		}
		if (j < rawTokens.length && basename(rawTokens[j]) === "sudo") return true;
	}
	return false;
}

function matchHighRiskBash(pipelines: Pipeline[]): { label: string } | null {
	for (const pipeline of pipelines) {
		// Check `curl`/`wget ... | (ba|z)?sh`
		let sawDownloader = false;
		for (const stage of pipeline) {
			const unwrappedForPipe = unwrapStage(stage, true);
			if (unwrappedForPipe && unwrappedForPipe.length > 0) {
				const stageCmd = basename(unwrappedForPipe[0]);
				if (sawDownloader && SHELL_NAMES.has(stageCmd)) {
					return { label: "curl/wget piped to shell" };
				}
				if (stageCmd === "curl" || stageCmd === "wget") {
					sawDownloader = true;
				}
			}
		}

		for (const stage of pipeline) {
			// Check `sudo` before stripping wrappers
			if (hasSudoCommand(stage)) {
				return { label: "sudo command" };
			}
			const withoutEnvOnly = unwrapStage(stage, true);
			if (!withoutEnvOnly || withoutEnvOnly.length === 0) continue;

			const cmdName = basename(withoutEnvOnly[0]);
			const args = withoutEnvOnly.slice(1);

			if (cmdName === "git") {
				const gitCmd = getGitSubcommand(withoutEnvOnly);
				if (gitCmd) {
					if (gitCmd.subcommand === "push") {
						return { label: "git push requires explicit approval" };
					}
					if (gitCmd.subcommand === "reset" && gitCmd.args.includes("--hard")) {
						return { label: "git reset --hard" };
					}
					if (
						gitCmd.subcommand === "clean" &&
						gitCmd.args.some(
							(arg) =>
								arg === "--force" ||
								(arg.startsWith("-") && !arg.startsWith("--") && arg.slice(1).includes("f")),
						)
					) {
						return { label: "git clean -f" };
					}
				}
			}

			if (isRecursiveForceRm(withoutEnvOnly)) {
				return { label: "recursive rm" };
			}

			if ((cmdName === "chmod" || cmdName === "chown") && args.some((a) => /^0?777$/.test(a))) {
				return { label: "chmod/chown 777" };
			}

			if (cmdName === "dd" && args.some((a) => a.startsWith("if="))) {
				return { label: "dd raw disk/block copy" };
			}

			if (/^mkfs(\.[A-Za-z0-9_-]+)?$/.test(cmdName)) {
				return { label: "mkfs filesystem format" };
			}
		}
	}

	return null;
}

function rewriteWithRtk(rtkBin: string, trimmed: string): string | null {
	try {
		const result = spawnSync(rtkBin, ["rewrite", trimmed], {
			encoding: "utf8",
			timeout: 1500,
			stdio: ["ignore", "pipe", "ignore"],
		});
		if (result.error || result.signal) return null;
		// rtk rewrite exit contract: 0 = rewrite, 3 = advisory rewrite, 1 = no RTK equivalent.
		if (result.status !== 0 && result.status !== 3) return null;
		const rewritten = (result.stdout ?? "").trim();
		if (!rewritten || rewritten === trimmed) return null;
		return rewritten;
	} catch {
		return null;
	}
}

export default function guardrailsRtkExtension(pi: ExtensionAPI): void {
	const home = homedir();
	const isGentoo = process.platform === "linux" && existsSync("/etc/gentoo-release");
	const rtkDisabledAtInit = process.env.PI_DISABLE_RTK === "1" || process.env.RTK_DISABLED === "1";
	const rtkBin = rtkDisabledAtInit ? null : findExecutable("rtk");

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

	const rawSecretPaths = [
		resolve(home, ".pi", "agent", "auth.json"),
		resolve(home, ".pi", "agent", "mcp-auth.json"),
		resolve(home, ".config", "ai-assistant", "env"),
		resolve(home, ".claude", ".credentials.json"),
		resolve(home, ".codex", "auth.json"),
	];
	const secretFiles = new Set<string>();
	for (const p of rawSecretPaths) {
		secretFiles.add(p);
		secretFiles.add(canonicalizePath(p));
	}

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
				if (
					resolvedPath.endsWith(`${sep}.git`) ||
					(resolvedPath.includes(gitMarker) && base !== "COMMIT_EDITMSG")
				) {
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

		// Hard guardrails: ALWAYS enforced, even with --dangerously-skip-permissions.
		if (NO_VERIFY_PATTERN.test(trimmed)) {
			return {
				block: true,
				reason: "Red line: --no-verify is prohibited; fix hook/lint issues instead of bypassing them.",
			};
		}

		const pipelines = parseShellPipelines(trimmed);
		const secretLeakReason = checkBashSecretLeak(trimmed, pipelines, ctx.cwd, secretFiles);
		if (secretLeakReason) {
			return {
				block: true,
				reason: secretLeakReason,
			};
		}

		const envDumpReason = checkRawEnvDump(pipelines);
		if (envDumpReason) {
			return {
				block: true,
				reason: envDumpReason,
			};
		}

		if (isGentoo && GENTOO_UV_PATTERN.test(trimmed) && !/--no-python-downloads\b/.test(trimmed)) {
			return {
				block: true,
				reason:
					"Gentoo host Python rule: pass --python /usr/bin/python3 --no-python-downloads to uv sync/venv so glibc loads /usr/lib64/libcuda.so.1.",
			};
		}

		// High-risk guardrails: prompted in TUI, hard-blocked headless, bypassed with skip-perms.
		const matchedRisk = matchHighRiskBash(pipelines);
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

		// Transparent RTK command rewriting via `rtk rewrite` single source of truth.
		if (
			rtkBin &&
			process.env.PI_DISABLE_RTK !== "1" &&
			process.env.RTK_DISABLED !== "1" &&
			!/^rtk(?:\s|$)/.test(trimmed) &&
			trimmed !== rtkBin &&
			!trimmed.startsWith(`${rtkBin} `)
		) {
			const rewritten = rewriteWithRtk(rtkBin, trimmed);
			if (rewritten) {
				event.input.command = rewritten;
			}
		}

		return undefined;
	});
}
