/**
 * AI Hub Subagent Extension
 *
 * Registers the `subagent` tool to delegate focused tasks to isolated `pi`
 * subprocesses (`--mode json -p --no-session --no-extensions`), keeping the
 * parent context clean and reporting child usage back via `pi.appendUsage()`.
 *
 * Built-in roles:
 * - `scout`: read-only fast codebase/doc exploration (`read,grep,find,ls`)
 * - `reviewer`: read-only cold-eyes code/diff/security review (`read,grep,find,ls`)
 * - `worker`: focused implementation/verification in isolated context
 *
 * Modes:
 * - Single: `{ role, task, cwd?, model?, thinking? }`
 * - Parallel: `{ tasks: [{ role, task, cwd?, model?, thinking? }, ...] }` (concurrency <= 4)
 * - Chain: `{ chain: [{ role, task, cwd?, model?, thinking? }, ...] }` (`{previous}` substitution)
 */

import { spawn } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import type { Api, AssistantMessage, Message, Model, ModelThinkingLevel, Usage } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext, JsonAgentSessionEvent } from "@earendil-works/pi-coding-agent";

export type BuiltInRoleName = "scout" | "reviewer" | "worker";

export interface RoleDefinition {
	name: BuiltInRoleName;
	description: string;
	tools: readonly string[];
	preferredModels: ReadonlyArray<readonly [string, string]>;
	defaultThinking: ModelThinkingLevel;
	inheritParentModel?: boolean;
	systemPrompt: string;
}

export interface SubagentTaskSpec {
	role: BuiltInRoleName;
	task: string;
	cwd?: string;
	model?: string;
	thinking?: ModelThinkingLevel;
}

export interface SubagentParams {
	role?: BuiltInRoleName;
	task?: string;
	cwd?: string;
	model?: string;
	thinking?: ModelThinkingLevel;
	tasks?: SubagentTaskSpec[];
	chain?: SubagentTaskSpec[];
	concurrency?: number;
}

export interface SubagentUsageBucket {
	provider: string;
	model: string;
	usage: Usage;
	turns: number;
}

export interface SubagentRunResult {
	role: BuiltInRoleName;
	task: string;
	cwd: string;
	status: "completed" | "failed" | "aborted";
	exitCode: number | null;
	terminationSignal?: NodeJS.Signals;
	output: string;
	stderr: string;
	errorMessage?: string;
	stopReason?: string;
	model?: string;
	turns: number;
	usageByModel: SubagentUsageBucket[];
	step?: number;
}

export interface SubagentDetails {
	mode: "single" | "parallel" | "chain";
	results: SubagentRunResult[];
	isError: boolean;
}

export const MAX_SUBAGENT_DEPTH = 1;
export const MAX_PARALLEL_TASKS = 8;
export const MAX_CONCURRENCY = 4;
const PER_RESULT_MAX_BYTES = 48 * 1024;

export const BUILT_IN_ROLES: Readonly<Record<BuiltInRoleName, RoleDefinition>> = {
	scout: {
		name: "scout",
		description: "Fast read-only codebase and documentation exploration",
		tools: ["read", "grep", "find", "ls"],
		preferredModels: [
			["google-ai-ultra", "gemini-3.5-flash-lite"],
			["deepseek", "deepseek-flash"],
			["google-ai-ultra", "gemini-4-hydrogen"],
			["local-qwen4", "qwen4-35b-a3b"],
		],
		defaultThinking: "low",
		systemPrompt: [
			"You are a fast, strictly read-only codebase scout.",
			"Explore the requested files, symbols, configs, and call paths concisely.",
			"Always cite exact file paths and line numbers for every finding.",
			"Never claim to have modified files.",
		].join("\n"),
	},
	reviewer: {
		name: "reviewer",
		description: "Read-only cold-eyes code, diff, and security review",
		tools: ["read", "grep", "find", "ls"],
		preferredModels: [
			["deepseek", "deepseek-v4-pro"],
			["google-ai-ultra", "gemini-4-carbon"],
			["anthropic", "claude-sonnet-5-6"],
			["google-ai-ultra", "gemini-4-neon"],
			["google-ai-ultra", "gemini-helium"],
		],
		defaultThinking: "high",
		systemPrompt: [
			"You are a strictly read-only cold-eyes code and security reviewer.",
			"Inspect the target files/diffs for correctness bugs, edge cases, regressions, invariants, and security red lines.",
			"Group findings by severity (BLOCKER / ADVISORY) with exact file paths, line numbers, and concrete fixes.",
			"Never modify files or access credential files.",
		].join("\n"),
	},
	worker: {
		name: "worker",
		description: "Focused implementation and verification task in isolated context",
		tools: ["read", "bash", "edit", "write", "grep", "find", "ls"],
		preferredModels: [
			["google-ai-ultra", "gemini-4-neon"],
			["google-ai-ultra", "gemini-helium"],
			["anthropic", "claude-sonnet-5-6"],
			["deepseek", "deepseek-v4-pro"],
			["openai-codex", "gpt-6.3-astra"],
			["local-qwen4", "qwen4-35b-a3b"],
		],
		defaultThinking: "medium",
		inheritParentModel: true,
		systemPrompt: [
			"You are a focused implementation and verification worker running in an isolated context.",
			"Complete only the assigned task within the working directory, run relevant checks/tests, and report concrete results with file paths.",
			"Never run git push, never use --no-verify, and never read or echo secret/credential files.",
		].join("\n"),
	},
};

const VALID_ROLES = new Set<string>(Object.keys(BUILT_IN_ROLES));
const VALID_THINKING = new Set<string>(["off", "minimal", "low", "medium", "high", "xhigh", "max"]);

const ROLE_ENUM_SCHEMA = {
	type: "string",
	enum: ["scout", "reviewer", "worker"],
	description: "Built-in subagent role: scout (read-only explore), reviewer (read-only audit), or worker (focused edits/checks).",
};

const THINKING_ENUM_SCHEMA = {
	type: "string",
	enum: ["off", "minimal", "low", "medium", "high", "xhigh", "max"],
	description: "Optional thinking level override for the child run.",
};

const TASK_ITEM_SCHEMA = {
	type: "object",
	properties: {
		role: ROLE_ENUM_SCHEMA,
		task: { type: "string", description: "Self-contained task instructions for the subagent." },
		cwd: { type: "string", description: "Optional working directory (relative to current cwd or absolute)." },
		model: { type: "string", description: "Optional physical provider/modelId override." },
		thinking: THINKING_ENUM_SCHEMA,
	},
	required: ["role", "task"],
	additionalProperties: false,
};

const CHAIN_ITEM_SCHEMA = {
	type: "object",
	properties: {
		role: ROLE_ENUM_SCHEMA,
		task: { type: "string", description: "Task instructions; supports {previous} placeholder for prior step output." },
		cwd: { type: "string", description: "Optional working directory (relative to current cwd or absolute)." },
		model: { type: "string", description: "Optional physical provider/modelId override." },
		thinking: THINKING_ENUM_SCHEMA,
	},
	required: ["role", "task"],
	additionalProperties: false,
};

export const SUBAGENT_TOOL_SCHEMA = {
	type: "object",
	properties: {
		role: ROLE_ENUM_SCHEMA,
		task: { type: "string", description: "Task to delegate (single mode)." },
		cwd: { type: "string", description: "Optional working directory for single mode." },
		model: { type: "string", description: "Optional physical provider/modelId override for single mode." },
		thinking: THINKING_ENUM_SCHEMA,
		tasks: {
			type: "array",
			items: TASK_ITEM_SCHEMA,
			description: `Parallel subagent tasks (max ${MAX_PARALLEL_TASKS}, concurrency <= ${MAX_CONCURRENCY}).`,
		},
		chain: {
			type: "array",
			items: CHAIN_ITEM_SCHEMA,
			description: "Sequential subagent steps; use {previous} in task to inject the prior step's output.",
		},
		concurrency: {
			type: "integer",
			minimum: 1,
			maximum: MAX_CONCURRENCY,
			description: `Optional max concurrency for parallel mode (1..${MAX_CONCURRENCY}, default ${MAX_CONCURRENCY}).`,
		},
	},
	additionalProperties: false,
} as const;

export function getSubagentDepth(env: NodeJS.ProcessEnv = process.env): number {
	const raw = Number.parseInt(env.PI_SUBAGENT_DEPTH ?? "0", 10);
	return Number.isFinite(raw) && raw > 0 ? raw : 0;
}

function isPhysicalModel(model: Model<Api> | undefined): model is Model<Api> {
	if (!model) return false;
	return model.api !== "pi-virtual" && model.provider !== "ai-hub";
}

function isVirtualModelSpec(
	spec: string,
	ctx: Pick<ExtensionContext, "model" | "modelRegistry">,
): boolean {
	const trimmed = spec.trim();
	if (!trimmed) return false;
	const slashIdx = trimmed.indexOf("/");
	const provider = slashIdx >= 0 ? trimmed.slice(0, slashIdx) : "";
	const rawModelId = slashIdx >= 0 ? trimmed.slice(slashIdx + 1) : trimmed;
	const modelId = rawModelId.split(":")[0] ?? rawModelId;

	if (provider === "ai-hub") return true;

	if (ctx.model) {
		const ctxKey = `${ctx.model.provider}/${ctx.model.id}`;
		if ((trimmed === ctxKey || (provider === ctx.model.provider && modelId === ctx.model.id)) && !isPhysicalModel(ctx.model)) {
			return true;
		}
	}

	const registry = ctx.modelRegistry;
	if (registry) {
		if (provider && typeof registry.find === "function") {
			const found = registry.find(provider, modelId);
			if (found && !isPhysicalModel(found)) return true;
		}
		const pool =
			typeof registry.getAll === "function"
				? registry.getAll()
				: typeof registry.getAvailable === "function"
					? registry.getAvailable()
					: [];
		for (const candidate of pool) {
			if (!candidate) continue;
			const matches = provider
				? candidate.provider === provider && candidate.id === modelId
				: candidate.id === modelId;
			if (matches && !isPhysicalModel(candidate)) {
				return true;
			}
		}
	}
	return false;
}

export function resolveRoleModel(
	role: BuiltInRoleName,
	ctx: Pick<ExtensionContext, "model" | "thinkingLevel" | "modelRegistry">,
	overrideModel?: string,
	overrideThinking?: ModelThinkingLevel,
): { model?: string; thinking?: ModelThinkingLevel } {
	const def = BUILT_IN_ROLES[role];
	const thinking =
		overrideThinking && VALID_THINKING.has(overrideThinking)
			? overrideThinking
			: def.inheritParentModel && ctx.thinkingLevel
				? (ctx.thinkingLevel as ModelThinkingLevel)
				: def.defaultThinking;

	if (overrideModel && overrideModel.trim() && !isVirtualModelSpec(overrideModel, ctx)) {
		return { model: overrideModel.trim(), thinking };
	}

	if (def.inheritParentModel && isPhysicalModel(ctx.model)) {
		return { model: `${ctx.model.provider}/${ctx.model.id}`, thinking };
	}

	const registry = ctx.modelRegistry;
	if (registry && typeof registry.getAvailable === "function") {
		const available = registry
			.getAvailable()
			.filter(
				(m) =>
					isPhysicalModel(m) &&
					(typeof registry.hasConfiguredAuth !== "function" || registry.hasConfiguredAuth(m)),
			);
		const byKey = new Map<string, Model<Api>>();
		for (const m of available) {
			byKey.set(`${m.provider}/${m.id}`, m);
		}
		for (const [provider, id] of def.preferredModels) {
			const hit = byKey.get(`${provider}/${id}`);
			if (hit) {
				return { model: `${hit.provider}/${hit.id}`, thinking };
			}
		}
	}

	// Fallback if modelRegistry wasn't populated (e.g. unit harness or isolated catalog):
	if (!def.inheritParentModel && def.preferredModels.length > 0) {
		const [provider, id] = def.preferredModels[0];
		return { model: `${provider}/${id}`, thinking };
	}
	return { model: undefined, thinking };
}

export function buildSubagentArgs(options: {
	role: BuiltInRoleName;
	task: string;
	model?: string;
	thinking?: ModelThinkingLevel;
	systemPromptPath?: string;
}): string[] {
	const def = BUILT_IN_ROLES[options.role];
	const args: string[] = ["--mode", "json", "-p", "--no-session", "--no-extensions"];
	if (options.model) {
		args.push("--model", options.model);
	}
	if (options.thinking) {
		args.push("--thinking", options.thinking);
	}
	if (def.tools.length > 0) {
		args.push("--tools", def.tools.join(","));
	}
	if (options.systemPromptPath) {
		args.push("--append-system-prompt", options.systemPromptPath);
	}
	args.push(`Task: ${options.task}`);
	return args;
}

export function getPiInvocation(args: string[], env: NodeJS.ProcessEnv = process.env): { command: string; args: string[] } {
	const explicitBin = env.PI_SUBAGENT_BIN?.trim();
	if (explicitBin) {
		return { command: explicitBin, args };
	}

	const currentScript = process.argv[1];
	const isBunVirtualScript =
		currentScript !== undefined &&
		(currentScript.startsWith("/$bunfs/root/") || /^[A-Za-z]:[\\/]~BUN[\\/]root[\\/]/.test(currentScript));
	if (
		currentScript &&
		!isBunVirtualScript &&
		/(?:pi-coding-agent|[/\\]pi(?:\.js|\.mjs|\.cjs)?$)/.test(currentScript) &&
		fs.existsSync(currentScript)
	) {
		return { command: process.execPath, args: [currentScript, ...args] };
	}

	const execName = path.basename(process.execPath).toLowerCase();
	if (execName === "pi" || execName === "pi.exe") {
		return { command: process.execPath, args };
	}

	return { command: "pi", args };
}

/**
 * Strict LF-only byte stream line splitter (never splits on Unicode U+2028/U+2029).
 */
export class StrictLfLineBuffer {
	private remainder: Buffer = Buffer.alloc(0);

	push(chunk: Buffer): string[] {
		const data = this.remainder.length > 0 ? Buffer.concat([this.remainder, chunk]) : chunk;
		const lines: string[] = [];
		let start = 0;
		for (let i = 0; i < data.length; i++) {
			if (data[i] === 0x0a) {
				let end = i;
				if (end > start && data[end - 1] === 0x0d) {
					end -= 1;
				}
				lines.push(data.subarray(start, end).toString("utf8"));
				start = i + 1;
			}
		}
		this.remainder = start < data.length ? Buffer.from(data.subarray(start)) : Buffer.alloc(0);
		return lines;
	}

	flush(): string | undefined {
		if (this.remainder.length === 0) return undefined;
		let end = this.remainder.length;
		if (end > 0 && this.remainder[end - 1] === 0x0d) {
			end -= 1;
		}
		const line = this.remainder.subarray(0, end).toString("utf8");
		this.remainder = Buffer.alloc(0);
		return line;
	}
}

function createEmptyUsage(): Usage {
	return {
		input: 0,
		output: 0,
		cacheRead: 0,
		cacheWrite: 0,
		totalTokens: 0,
		cost: {
			input: 0,
			output: 0,
			cacheRead: 0,
			cacheWrite: 0,
			total: 0,
		},
	};
}

function addUsage(target: Usage, delta: Usage | undefined): void {
	if (!delta) return;
	target.input += Number(delta.input || 0);
	target.output += Number(delta.output || 0);
	target.cacheRead += Number(delta.cacheRead || 0);
	target.cacheWrite += Number(delta.cacheWrite || 0);
	target.totalTokens += Number(delta.totalTokens || 0);
	if (typeof delta.reasoning === "number") {
		target.reasoning = (target.reasoning ?? 0) + delta.reasoning;
	}
	if (typeof delta.cacheWrite1h === "number") {
		target.cacheWrite1h = (target.cacheWrite1h ?? 0) + delta.cacheWrite1h;
	}
	if (delta.cost) {
		target.cost.input += Number(delta.cost.input || 0);
		target.cost.output += Number(delta.cost.output || 0);
		target.cost.cacheRead += Number(delta.cost.cacheRead || 0);
		target.cost.cacheWrite += Number(delta.cost.cacheWrite || 0);
		target.cost.total += Number(delta.cost.total || 0);
		if (delta.cost.totalFromProvider) {
			target.cost.totalFromProvider = true;
		}
	}
}

function hasNonZeroUsage(usage: Usage): boolean {
	return (
		usage.input > 0 ||
		usage.output > 0 ||
		usage.cacheRead > 0 ||
		usage.cacheWrite > 0 ||
		usage.totalTokens > 0 ||
		usage.cost.total > 0
	);
}

function extractAssistantText(message: AssistantMessage): string {
	if (!Array.isArray(message.content)) return "";
	return message.content
		.filter((part): part is { type: "text"; text: string } => part?.type === "text" && typeof part.text === "string")
		.map((part) => part.text)
		.join("\n")
		.trim();
}

export function aggregateAssistantUsage(messages: readonly Message[]): SubagentUsageBucket[] {
	const buckets = new Map<string, SubagentUsageBucket>();
	for (const msg of messages) {
		if (msg.role !== "assistant") continue;
		const assistant = msg as AssistantMessage;
		const provider = typeof assistant.provider === "string" && assistant.provider ? assistant.provider : "unknown";
		const model = typeof assistant.model === "string" && assistant.model ? assistant.model : "unknown";
		const key = `${provider}/${model}`;
		let bucket = buckets.get(key);
		if (!bucket) {
			bucket = { provider, model, usage: createEmptyUsage(), turns: 0 };
			buckets.set(key, bucket);
		}
		bucket.turns += 1;
		addUsage(bucket.usage, assistant.usage);
	}
	return Array.from(buckets.values()).filter((bucket) => hasNonZeroUsage(bucket.usage));
}

function truncateUtf8(text: string, maxBytes = PER_RESULT_MAX_BYTES): string {
	const totalBytes = Buffer.byteLength(text, "utf8");
	if (totalBytes <= maxBytes) return text;
	let sliced = Buffer.from(text, "utf8").subarray(0, maxBytes).toString("utf8");
	if (sliced.endsWith("\uFFFD")) {
		sliced = sliced.slice(0, -1);
	}
	const omitted = totalBytes - Buffer.byteLength(sliced, "utf8");
	return `${sliced}\n\n[Output truncated: ${omitted} bytes omitted]`;
}

async function mapWithConcurrencyLimit<TIn, TOut>(
	items: readonly TIn[],
	concurrency: number,
	fn: (item: TIn, index: number) => Promise<TOut>,
): Promise<TOut[]> {
	if (items.length === 0) return [];
	const limit = Math.max(1, Math.min(concurrency, items.length));
	const results = new Array<TOut>(items.length);
	let nextIndex = 0;
	const workers = Array.from({ length: limit }, async () => {
		while (true) {
			const idx = nextIndex++;
			if (idx >= items.length) return;
			results[idx] = await fn(items[idx], idx);
		}
	});
	await Promise.all(workers);
	return results;
}

async function writeTempSystemPrompt(role: BuiltInRoleName, prompt: string): Promise<{ dir: string; filePath: string }> {
	const dir = await fs.promises.mkdtemp(path.join(os.tmpdir(), "pi-hub-subagent-"));
	const filePath = path.join(dir, `role-${role}.md`);
	await fs.promises.writeFile(filePath, prompt, { encoding: "utf8", mode: 0o600 });
	return { dir, filePath };
}

function reportChildUsage(pi: ExtensionAPI, result: SubagentRunResult): void {
	if (typeof pi.appendUsage !== "function") return;
	for (const bucket of result.usageByModel) {
		if (!hasNonZeroUsage(bucket.usage)) continue;
		const note = result.step ? `${result.role}#${result.step}` : result.role;
		try {
			pi.appendUsage({
				kind: "subagent",
				provider: bucket.provider,
				model: bucket.model,
				usage: bucket.usage,
				note,
			});
		} catch {
			// Best-effort usage accounting; never fail the tool result on telemetry error.
		}
	}
}

function formatFailureText(result: SubagentRunResult): string {
	const parts: string[] = [];
	if (result.errorMessage) parts.push(`Error: ${result.errorMessage}`);
	if (result.terminationSignal) parts.push(`Signal: ${result.terminationSignal}`);
	if (result.stderr.trim()) parts.push(`stderr: ${result.stderr.trim()}`);
	if (result.output.trim()) parts.push(`Output: ${result.output.trim()}`);
	return parts.join("\n\n") || "(no output)";
}

async function runSingleSubagent(
	pi: ExtensionAPI,
	ctx: ExtensionContext,
	spec: SubagentTaskSpec,
	depth: number,
	step: number | undefined,
	signal: AbortSignal | undefined,
	onProgress?: (text: string) => void,
): Promise<SubagentRunResult> {
	const effectiveCwd = path.resolve(ctx.cwd, spec.cwd ?? ".");
	if (signal?.aborted) {
		return {
			role: spec.role,
			task: spec.task,
			cwd: effectiveCwd,
			status: "aborted",
			exitCode: null,
			output: "",
			stderr: "",
			errorMessage: "Subagent aborted before starting",
			turns: 0,
			usageByModel: [],
			step,
		};
	}

	if (!VALID_ROLES.has(spec.role)) {
		return {
			role: spec.role,
			task: spec.task,
			cwd: effectiveCwd,
			status: "failed",
			exitCode: null,
			output: "",
			stderr: "",
			errorMessage: `Unknown subagent role "${String(spec.role)}". Expected one of: scout, reviewer, worker.`,
			turns: 0,
			usageByModel: [],
			step,
		};
	}

	if (!fs.existsSync(effectiveCwd)) {
		return {
			role: spec.role,
			task: spec.task,
			cwd: effectiveCwd,
			status: "failed",
			exitCode: null,
			output: "",
			stderr: "",
			errorMessage: `Working directory does not exist: ${effectiveCwd}`,
			turns: 0,
			usageByModel: [],
			step,
		};
	}

	const roleDef = BUILT_IN_ROLES[spec.role];
	const resolved = resolveRoleModel(spec.role, ctx, spec.model, spec.thinking);
	let tmpDir: string | undefined;
	let tmpPromptPath: string | undefined;

	try {
		if (roleDef.systemPrompt.trim()) {
			const tmp = await writeTempSystemPrompt(spec.role, roleDef.systemPrompt);
			tmpDir = tmp.dir;
			tmpPromptPath = tmp.filePath;
		}

		const cliArgs = buildSubagentArgs({
			role: spec.role,
			task: spec.task,
			model: resolved.model,
			thinking: resolved.thinking,
			systemPromptPath: tmpPromptPath,
		});
		const invocation = getPiInvocation(cliArgs);

		const messages: Message[] = [];
		let stderr = "";
		let lastText = "";
		let stopReason: string | undefined;
		let errorMessage: string | undefined;
		let modelUsed = resolved.model;
		let wasAborted = false;

		const lineBuffer = new StrictLfLineBuffer();
		const handleLine = (line: string) => {
			if (!line.trim()) return;
			let event: JsonAgentSessionEvent;
			try {
				event = JSON.parse(line) as JsonAgentSessionEvent;
			} catch {
				return;
			}
			if (event.type !== "message_end" || !event.message) return;
			const msg = event.message as Message;
			if (msg.role !== "user" && msg.role !== "assistant" && msg.role !== "toolResult") return;
			messages.push(msg);
			if (msg.role === "assistant") {
				const assistant = msg as AssistantMessage;
				const text = extractAssistantText(assistant);
				if (text) {
					lastText = text;
					onProgress?.(text);
				}
				if (assistant.provider && assistant.model) {
					modelUsed = `${assistant.provider}/${assistant.model}`;
				} else if (assistant.model) {
					modelUsed = assistant.model;
				}
				stopReason = assistant.stopReason;
				if (assistant.errorMessage) {
					errorMessage = assistant.errorMessage;
				}
			}
		};

		const childEnv: NodeJS.ProcessEnv = {
			...process.env,
			PI_SUBAGENT_DEPTH: String(depth + 1),
		};

		const outcome = await new Promise<{
			code: number | null;
			signal: NodeJS.Signals | null;
			spawnError?: Error;
		}>((resolvePromise) => {
			let settled = false;
			let exited = false;
			let killTimer: ReturnType<typeof setTimeout> | undefined;
			let proc: ReturnType<typeof spawn>;

			const finish = (res: { code: number | null; signal: NodeJS.Signals | null; spawnError?: Error }) => {
				if (settled) return;
				settled = true;
				if (killTimer) clearTimeout(killTimer);
				signal?.removeEventListener("abort", abortChild);
				resolvePromise(res);
			};

			const abortChild = () => {
				if (settled || exited || !proc || proc.exitCode !== null || proc.signalCode !== null) return;
				wasAborted = true;
				proc.kill("SIGTERM");
				killTimer = setTimeout(() => {
					if (!settled && !exited) proc.kill("SIGKILL");
				}, 4000);
			};

			try {
				proc = spawn(invocation.command, invocation.args, {
					cwd: effectiveCwd,
					env: childEnv,
					shell: false,
					stdio: ["ignore", "pipe", "pipe"],
				});
			} catch (err) {
				finish({
					code: null,
					signal: null,
					spawnError: err instanceof Error ? err : new Error(String(err)),
				});
				return;
			}

			proc.stdout?.on("data", (chunk: Buffer) => {
				const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
				for (const line of lineBuffer.push(buf)) {
					handleLine(line);
				}
			});
			proc.stderr?.on("data", (chunk: Buffer) => {
				stderr += chunk.toString("utf8");
			});
			proc.on("exit", () => {
				exited = true;
			});
			proc.on("close", (code, termSignal) => {
				const trailing = lineBuffer.flush();
				if (trailing) handleLine(trailing);
				finish({ code, signal: termSignal });
			});
			proc.on("error", (err) => {
				finish({ code: null, signal: null, spawnError: err });
			});

			if (signal) {
				if (signal.aborted) abortChild();
				else signal.addEventListener("abort", abortChild, { once: true });
			}
		});

		let status: SubagentRunResult["status"] = "completed";
		if (wasAborted || stopReason === "aborted") {
			status = "aborted";
			errorMessage ||= "Subagent aborted";
		} else if (outcome.spawnError) {
			status = "failed";
			errorMessage = `Failed to spawn subagent: ${outcome.spawnError.message}`;
		} else if (outcome.signal) {
			status = "failed";
			errorMessage ||= `Subagent terminated by signal ${outcome.signal}`;
		} else if (outcome.code !== 0) {
			status = "failed";
			errorMessage ||= `Subagent exited with code ${outcome.code}`;
		} else if (stopReason === "error") {
			status = "failed";
			errorMessage ||= "Subagent ended with model error";
		}

		const usageByModel = aggregateAssistantUsage(messages);
		const turns = messages.filter((m) => m.role === "assistant").length;
		const result: SubagentRunResult = {
			role: spec.role,
			task: spec.task,
			cwd: effectiveCwd,
			status,
			exitCode: outcome.code,
			terminationSignal: outcome.signal ?? undefined,
			output: lastText,
			stderr,
			errorMessage,
			stopReason,
			model: modelUsed,
			turns,
			usageByModel,
			step,
		};

		reportChildUsage(pi, result);
		return result;
	} finally {
		if (tmpPromptPath) {
			try {
				fs.unlinkSync(tmpPromptPath);
			} catch {
				/* ignore */
			}
		}
		if (tmpDir) {
			try {
				fs.rmdirSync(tmpDir);
			} catch {
				/* ignore */
			}
		}
	}
}

export default function subagentExtension(pi: ExtensionAPI): void {
	pi.on("tool_result", (event) => {
		if (event.toolName !== "subagent") return;
		const details = event.details as SubagentDetails | undefined;
		if (details?.isError) return { isError: true };
	});

	pi.registerTool({
		name: "subagent",
		label: "Subagent",
		description: [
			"Delegate focused tasks to isolated Pi subagents without polluting the parent context.",
			"Built-in roles: scout (read-only fast exploration), reviewer (read-only cold-eyes audit), worker (focused edits/checks).",
			"Modes: single ({ role, task }), parallel ({ tasks: [...] }, concurrency <= 4), or chain ({ chain: [...] } with {previous} substitution).",
		].join(" "),
		promptSnippet: "Delegate focused tasks to isolated subagents (scout, reviewer, worker) in single, parallel, or chain mode",
		parameters: SUBAGENT_TOOL_SCHEMA as never,
		async execute(_toolCallId, rawParams, signal, onUpdate, ctx) {
			const params = (rawParams ?? {}) as SubagentParams;
			const depth = getSubagentDepth();
			if (depth >= MAX_SUBAGENT_DEPTH) {
				const msg = `Subagent recursion blocked: PI_SUBAGENT_DEPTH=${depth} reached max depth ${MAX_SUBAGENT_DEPTH}.`;
				return {
					content: [{ type: "text", text: msg }],
					details: { mode: "single", results: [], isError: true } satisfies SubagentDetails,
				};
			}

			const hasSingle = Boolean(params.role && params.task);
			const hasParallel = Array.isArray(params.tasks) && params.tasks.length > 0;
			const hasChain = Array.isArray(params.chain) && params.chain.length > 0;
			const modeCount = Number(hasSingle) + Number(hasParallel) + Number(hasChain);

			if (modeCount !== 1) {
				return {
					content: [
						{
							type: "text",
							text: "Invalid subagent parameters: provide exactly one of { role, task }, { tasks: [...] }, or { chain: [...] }.",
						},
					],
					details: { mode: "single", results: [], isError: true } satisfies SubagentDetails,
				};
			}

			if (hasSingle) {
				const spec: SubagentTaskSpec = {
					role: params.role!,
					task: params.task!,
					cwd: params.cwd,
					model: params.model,
					thinking: params.thinking,
				};
				const result = await runSingleSubagent(pi, ctx, spec, depth, undefined, signal, (text) => {
					onUpdate?.({
						content: [{ type: "text", text: truncateUtf8(text) }],
						details: { mode: "single", results: [], isError: false } satisfies SubagentDetails,
					});
				});
				const isError = result.status !== "completed";
				const body = isError ? formatFailureText(result) : result.output || "(no output)";
				return {
					content: [{ type: "text", text: truncateUtf8(body) }],
					details: { mode: "single", results: [result], isError } satisfies SubagentDetails,
				};
			}

			if (hasParallel) {
				const tasks = params.tasks!;
				if (tasks.length > MAX_PARALLEL_TASKS) {
					return {
						content: [
							{
								type: "text",
								text: `Too many parallel subagent tasks (${tasks.length}); maximum is ${MAX_PARALLEL_TASKS}.`,
							},
						],
						details: { mode: "parallel", results: [], isError: true } satisfies SubagentDetails,
					};
				}

				const requestedConcurrency = typeof params.concurrency === "number" ? params.concurrency : MAX_CONCURRENCY;
				const concurrency = Math.max(1, Math.min(MAX_CONCURRENCY, Math.floor(requestedConcurrency)));
				const results = await mapWithConcurrencyLimit(tasks, concurrency, async (spec, idx) => {
					const res = await runSingleSubagent(pi, ctx, spec, depth, idx + 1, signal);
					return res;
				});

				const succeeded = results.filter((r) => r.status === "completed").length;
				const isError = succeeded !== results.length;
				const sections = results.map((r, idx) => {
					const body = r.status === "completed" ? r.output || "(no output)" : formatFailureText(r);
					return `### [${idx + 1}: ${r.role}] ${r.status}${r.model ? ` (${r.model})` : ""}\n\n${truncateUtf8(body, 20 * 1024)}`;
				});
				return {
					content: [
						{
							type: "text",
							text: truncateUtf8(`Parallel subagents: ${succeeded}/${results.length} succeeded\n\n${sections.join("\n\n---\n\n")}`),
						},
					],
					details: { mode: "parallel", results, isError } satisfies SubagentDetails,
				};
			}

			// Chain mode
			const chain = params.chain!;
			const results: SubagentRunResult[] = [];
			let previousOutput = "";
			for (let i = 0; i < chain.length; i++) {
				const rawStep = chain[i];
				const resolvedTask = rawStep.task.replace(/\{previous\}/g, previousOutput);
				const stepSpec: SubagentTaskSpec = { ...rawStep, task: resolvedTask };
				const res = await runSingleSubagent(pi, ctx, stepSpec, depth, i + 1, signal, (text) => {
					onUpdate?.({
						content: [{ type: "text", text: truncateUtf8(`Step ${i + 1}/${chain.length} (${rawStep.role}):\n${text}`) }],
						details: { mode: "chain", results: [...results], isError: false } satisfies SubagentDetails,
					});
				});
				results.push(res);
				if (res.status !== "completed") {
					return {
						content: [
							{
								type: "text",
								text: truncateUtf8(`Chain stopped at step ${i + 1} (${rawStep.role}):\n${formatFailureText(res)}`),
							},
						],
						details: { mode: "chain", results, isError: true } satisfies SubagentDetails,
					};
				}
				previousOutput = res.output;
			}

			const finalOutput = results[results.length - 1]?.output || "(no output)";
			return {
				content: [{ type: "text", text: truncateUtf8(finalOutput) }],
				details: { mode: "chain", results, isError: false } satisfies SubagentDetails,
			};
		},
	});
}
