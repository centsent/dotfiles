/**
 * Plan Mode Extension (AI Hub Edition)
 *
 * Read-only exploration mode toggled via `/plan`, `Ctrl+Alt+P`, or `--plan`.
 * Keeps `codegraph`, `codemode`, `tool_search`, and read-only tools active while
 * disabling `edit`/`write` and restricting `bash` to an allowlist of safe commands.
 * Preserves active plan todos, execution progress, and repo invariants across
 * context compaction via Pi 1.11's `session_before_compact` hook.
 */

import type { AgentMessage } from "@earendil-works/pi-agent-core";
import type { AssistantMessage, TextContent } from "@earendil-works/pi-ai";
import type {
	CompactionResult,
	ExtensionAPI,
	ExtensionContext,
	SessionBeforeCompactEvent,
	SessionBeforeCompactResult,
} from "@earendil-works/pi-coding-agent";
import {
	allStepsComplete,
	appendPlanStateToSummary,
	buildPlanCompactionInstructions,
	extractTodoItems,
	formatPlanCompactionBlock,
	isSafeCommand,
	markCompletedSteps,
	type PlanCompactionState,
	type TodoItem,
} from "./utils.ts";

const PLAN_MODE_TOOLS = ["read", "bash", "grep", "find", "ls"];
const NORMAL_MODE_TOOLS = ["read", "bash", "edit", "write"];
const PLAN_MODE_DISABLED_TOOLS = new Set<string>(["edit", "write"]);
const PLAN_MANAGED_TOOLS = new Set<string>([...PLAN_MODE_TOOLS, ...NORMAL_MODE_TOOLS]);

interface PlanModeState {
	enabled: boolean;
	todos?: TodoItem[];
	executing?: boolean;
	toolsBeforePlanMode?: string[];
}

function isAssistantMessage(m: AgentMessage): m is AssistantMessage {
	return m.role === "assistant" && Array.isArray(m.content);
}

function getTextContent(message: AssistantMessage): string {
	return message.content
		.map((block) => {
			if (block.type === "text") return block.text;
			if (block.type === "thinking") return (block as { thinking?: string }).thinking ?? "";
			return "";
		})
		.join("\n");
}

function serializeMessagesFallback(messages: AgentMessage[]): string {
	const lines: string[] = [];
	for (const msg of messages) {
		const role = msg.role ?? "unknown";
		const content = (msg as { content?: unknown }).content;
		let text = "";
		if (typeof content === "string") {
			text = content;
		} else if (Array.isArray(content)) {
			text = content
				.filter((b): b is { type: "text"; text: string } => b && typeof b === "object" && b.type === "text" && typeof b.text === "string")
				.map((b) => b.text)
				.join("\n");
		}
		if (text.trim()) {
			lines.push(`[${role}]: ${text.trim().slice(0, 1500)}`);
		}
	}
	return lines.join("\n\n");
}

export default function planModeExtension(pi: ExtensionAPI): void {
	let planModeEnabled = false;
	let executionMode = false;
	let todoItems: TodoItem[] = [];
	let toolsBeforePlanMode: string[] | undefined;

	pi.registerFlag("plan", {
		description: "Start in plan mode (read-only exploration)",
		type: "boolean",
		default: false,
	});

	function updateStatus(ctx: ExtensionContext): void {
		if (!ctx.ui) return;
		if (executionMode && todoItems.length > 0) {
			const completed = todoItems.filter((t) => t.completed).length;
			ctx.ui.setStatus("plan-mode", ctx.ui.theme.fg("accent", `plan ${completed}/${todoItems.length}`));
		} else if (planModeEnabled) {
			ctx.ui.setStatus("plan-mode", ctx.ui.theme.fg("warning", "plan"));
		} else {
			ctx.ui.setStatus("plan-mode", undefined);
		}

		if (executionMode && todoItems.length > 0) {
			const lines = todoItems.map((item) => {
				const text = item.text.length > 60 ? `${item.text.slice(0, 57)}...` : item.text;
				if (item.completed) {
					return ctx.ui.theme.fg("success", "[x] ") + ctx.ui.theme.fg("muted", ctx.ui.theme.strikethrough(text));
				}
				return `${ctx.ui.theme.fg("muted", "[ ] ")}${text}`;
			});
			ctx.ui.setWidget("plan-todos", lines);
		} else {
			ctx.ui.setWidget("plan-todos", undefined);
		}
	}

	function uniqueToolNames(toolNames: string[]): string[] {
		return [...new Set(toolNames)];
	}

	function getPlanModeTools(activeToolNames: string[]): string[] {
		return uniqueToolNames([
			...activeToolNames.filter((name) => !PLAN_MODE_DISABLED_TOOLS.has(name)),
			...PLAN_MODE_TOOLS,
		]);
	}

	function getNormalModeTools(activeToolNames: string[]): string[] {
		return uniqueToolNames([
			...NORMAL_MODE_TOOLS,
			...activeToolNames.filter((name) => !PLAN_MANAGED_TOOLS.has(name)),
		]);
	}

	function enablePlanModeTools(): void {
		if (toolsBeforePlanMode === undefined) {
			toolsBeforePlanMode = pi.getActiveTools();
		}
		pi.setActiveTools(getPlanModeTools(toolsBeforePlanMode));
	}

	function restoreNormalModeTools(): void {
		pi.setActiveTools(toolsBeforePlanMode ?? getNormalModeTools(pi.getActiveTools()));
		toolsBeforePlanMode = undefined;
	}

	function persistState(): void {
		pi.appendEntry("plan-mode", {
			enabled: planModeEnabled,
			todos: todoItems,
			executing: executionMode,
			toolsBeforePlanMode,
		});
	}

	function getCurrentPlanCompactionState(): PlanCompactionState {
		return {
			planModeEnabled,
			executionMode,
			todoItems: todoItems.map((t) => ({ ...t })),
		};
	}

	function togglePlanMode(ctx: ExtensionContext): void {
		planModeEnabled = !planModeEnabled;
		executionMode = false;
		todoItems = [];

		if (planModeEnabled) {
			enablePlanModeTools();
			ctx.ui.notify("Plan mode enabled. Built-in write tools disabled.");
		} else {
			restoreNormalModeTools();
			ctx.ui.notify("Plan mode disabled. Full access restored.");
		}
		updateStatus(ctx);
		persistState();
	}

	pi.registerCommand("plan", {
		description: "Toggle plan mode (read-only exploration)",
		handler: async (_args, ctx) => togglePlanMode(ctx),
	});

	pi.registerCommand("todos", {
		description: "Show current plan todo list",
		handler: async (_args, ctx) => {
			if (todoItems.length === 0) {
				ctx.ui.notify("No todos. Create a plan first with /plan", "info");
				return;
			}
			const list = todoItems.map((item, i) => `${i + 1}. ${item.completed ? "[x]" : "[ ]"} ${item.text}`).join("\n");
			ctx.ui.notify(`Plan Progress:\n${list}`, "info");
		},
	});

	pi.registerShortcut("ctrl+alt+p", {
		description: "Toggle plan mode",
		handler: async (ctx) => togglePlanMode(ctx),
	});

	pi.on("tool_call", async (event) => {
		if (!planModeEnabled || event.toolName !== "bash") return;
		const command = String(event.input.command ?? "");
		if (!isSafeCommand(command)) {
			return {
				block: true,
				reason: `Plan mode: command blocked (not allowlisted). Use /plan to exit plan mode first.\nCommand: ${command}`,
			};
		}
	});

	pi.on("context", async (event) => {
		if (planModeEnabled) return;
		return {
			messages: event.messages.filter((m) => {
				const msg = m as AgentMessage & { customType?: string };
				if (msg.customType === "plan-mode-context") return false;
				if (msg.role !== "user") return true;

				const content = msg.content;
				if (typeof content === "string") {
					return !content.includes("[PLAN MODE ACTIVE]");
				}
				if (Array.isArray(content)) {
					return !content.some(
						(c) => c.type === "text" && (c as TextContent).text?.includes("[PLAN MODE ACTIVE]"),
					);
				}
				return true;
			}),
		};
	});

	pi.on("before_agent_start", async (event) => {
		if (event.messageType !== "user") return;

		if (planModeEnabled) {
			return {
				message: {
					customType: "plan-mode-context",
					content: `[PLAN MODE ACTIVE]
You are in plan mode - a read-only exploration mode for safe architecture and code analysis.

Restrictions:
- Built-in edit and write tools are disabled
- Read-only tools, CodeGraph MCP, and codemode remain available
- Bash is restricted to an allowlist of read-only commands (including codegraph, rtk, git status/diff/log, uv run pytest/ai-evals, nix eval/flake check)

Use CodeGraph first when .codegraph/ exists, and use codemode / MCP tools (qwen4-obsidian, qwen4-web) when Vault or web lookups are needed.

Create a detailed numbered plan under a "Plan:" header:

Plan:
1. First step description
2. Second step description
...

Do NOT attempt to modify files - describe the exact changes and verification steps instead.`,
					display: false,
				},
			};
		}

		if (executionMode && todoItems.length > 0) {
			const remaining = todoItems.filter((t) => !t.completed);
			const todoList = remaining.map((t) => `${t.step}. ${t.text}`).join("\n");
			return {
				message: {
					customType: "plan-execution-context",
					content: `[EXECUTING PLAN - Full tool access enabled]

Remaining steps:
${todoList}

Execute each step in order.
After completing a step, include a [DONE:n] tag in your response.`,
					display: false,
				},
			};
		}
	});

	pi.on(
		"session_before_compact",
		async (event: SessionBeforeCompactEvent, ctx: ExtensionContext): Promise<SessionBeforeCompactResult | undefined> => {
			if (!planModeEnabled && !executionMode && todoItems.length === 0) {
				return undefined;
			}
			if (event.signal?.aborted) {
				return undefined;
			}

			const planState = getCurrentPlanCompactionState();
			const planBlock = formatPlanCompactionBlock(planState);
			const mergedInstructions = buildPlanCompactionInstructions(event.customInstructions, planState);
			const planDetails = {
				enabled: planState.planModeEnabled,
				executing: planState.executionMode,
				todos: planState.todoItems,
			};

			const model = ctx.model;
			const registry = ctx.modelRegistry;

			// Preferred path inside Pi 1.11: invoke Pi's built-in `compact()` with
			// our merged plan-preservation instructions and `modelRegistry.streamSimple`
			// (which automatically handles request auth and virtual models like `ai-hub/auto`).
			if (model && typeof registry?.streamSimple === "function") {
				try {
					const codingAgent = await import("@earendil-works/pi-coding-agent");
					if (typeof codingAgent.compact === "function") {
						const streamFn: Parameters<typeof codingAgent.compact>[7] = (m, context, options) =>
							registry.streamSimple(m, context, options);
						const result = await codingAgent.compact(
							event.preparation,
							model,
							undefined,
							undefined,
							mergedInstructions,
							event.signal,
							ctx.thinkingLevel,
							streamFn,
						);
						const baseDetails =
							result.details && typeof result.details === "object"
								? (result.details as Record<string, unknown>)
								: {};
						const compaction: CompactionResult = {
							...result,
							summary: appendPlanStateToSummary(result.summary, planBlock),
							details: { ...baseDetails, planMode: planDetails },
						};
						return { compaction };
					}
				} catch (error) {
					if (event.signal?.aborted) return undefined;
					// Fall through to `complete()` fallback if `@earendil-works/pi-coding-agent`
					// was not resolvable; otherwise fall back to Pi's default compaction.
					const code = (error as { code?: string } | null)?.code;
					if (code !== "ERR_MODULE_NOT_FOUND" && code !== "MODULE_NOT_FOUND") {
						ctx.ui?.notify?.(
							`Plan compaction fell back to default: ${error instanceof Error ? error.message : String(error)}`,
							"warning",
						);
						return undefined;
					}
				}
			}

			// Fallback path when `modelRegistry.complete()` is available (e.g. mocked test harness).
			if (model && typeof registry?.complete === "function") {
				try {
					const allMessages = [
						...(event.preparation.messagesToSummarize ?? []),
						...(event.preparation.turnPrefixMessages ?? []),
					];
					const conversationText = serializeMessagesFallback(allMessages);
					const prevBlock = event.preparation.previousSummary
						? `\n\n<previous-summary>\n${event.preparation.previousSummary}\n</previous-summary>`
						: "";
					const response = await registry.complete(
						model,
						{
							messages: [
								{
									role: "user",
									content: [
										{
											type: "text",
											text: `<conversation>\n${conversationText}\n</conversation>${prevBlock}\n\nSummarize this session concisely for continuation.\n\n${mergedInstructions}`,
										},
									],
									timestamp: Date.now(),
								},
							],
						},
						{
							signal: event.signal,
							cacheRetention: "none",
						},
					);
					const summaryText = response.content
						.filter((c): c is TextContent => c.type === "text")
						.map((c) => c.text)
						.join("\n")
						.trim();
					if (!summaryText) return undefined;
					return {
						compaction: {
							summary: appendPlanStateToSummary(summaryText, planBlock),
							firstKeptEntryId: event.preparation.firstKeptEntryId,
							tokensBefore: event.preparation.tokensBefore,
							usage: response.usage,
							details: { planMode: planDetails },
						},
					};
				} catch {
					return undefined;
				}
			}

			// Deterministic fallback when no model/registry is attached (unit tests / offline).
			const prior = event.preparation.previousSummary?.trim() ?? "";
			const note = event.customInstructions?.trim()
				? `## Compaction Focus\n${event.customInstructions.trim()}`
				: "";
			const baseSummary = [prior, note].filter(Boolean).join("\n\n");
			return {
				compaction: {
					summary: appendPlanStateToSummary(baseSummary, planBlock),
					firstKeptEntryId: event.preparation.firstKeptEntryId,
					tokensBefore: event.preparation.tokensBefore,
					details: { planMode: planDetails },
				},
			};
		},
	);

	pi.on("session_compact", async (_event, ctx) => {
		if (planModeEnabled || executionMode || todoItems.length > 0) {
			persistState();
			updateStatus(ctx);
		}
	});

	pi.on("turn_end", async (event, ctx) => {
		if (!executionMode || todoItems.length === 0) return;
		if (!isAssistantMessage(event.message)) return;
		markCompletedSteps(getTextContent(event.message), todoItems);
		updateStatus(ctx);
		persistState();
	});

	pi.on("agent_end", async (event, ctx) => {
		if (executionMode && todoItems.length > 0) {
			const lastAssistant = [...event.messages].reverse().find(isAssistantMessage);
			if (lastAssistant && allStepsComplete(getTextContent(lastAssistant))) {
				for (const t of todoItems) t.completed = true;
			}
			if (todoItems.every((t) => t.completed)) {
				const completedList = todoItems.map((t) => `~~${t.text}~~`).join("\n");
				pi.sendMessage(
					{ customType: "plan-complete", content: `**Plan Complete!**\n\n${completedList}`, display: true },
					{ deliverAs: "nextTurn" },
				);
				executionMode = false;
				todoItems = [];
				updateStatus(ctx);
				persistState();
			}
			return;
		}

		if (!planModeEnabled || !ctx.hasUI) return;

		const lastAssistant = [...event.messages].reverse().find(isAssistantMessage);
		if (lastAssistant) {
			const extracted = extractTodoItems(getTextContent(lastAssistant));
			if (extracted.length > 0) {
				todoItems = extracted;
			}
		}

		if (todoItems.length === 0) return;
		persistState();

		const todoListText = todoItems.map((t, i) => `${i + 1}. [ ] ${t.text}`).join("\n");
		const planTodoListMessage = {
			customType: "plan-todo-list",
			content: `**Plan Steps (${todoItems.length}):**\n\n${todoListText}`,
			display: true,
		};

		const choice = await ctx.ui.select("Plan mode - what next?", [
			"Execute the plan (track progress)",
			"Stay in plan mode",
			"Refine the plan",
		]);

		if (choice?.startsWith("Execute")) {
			const firstTodoItem = todoItems[0];
			if (!firstTodoItem) return;

			planModeEnabled = false;
			executionMode = true;
			restoreNormalModeTools();
			updateStatus(ctx);
			persistState();

			const remainingList = todoItems.map((t) => `${t.step}. ${t.text}`).join("\n");
			const execMessage = `Execute the plan.

Remaining steps:
${remainingList}

Start with: ${firstTodoItem.text}
After completing a step, include a [DONE:n] tag in your response.`;
			pi.sendMessage(planTodoListMessage, { deliverAs: "followUp" });
			pi.sendMessage(
				{ customType: "plan-mode-execute", content: execMessage, display: true },
				{ triggerTurn: true, deliverAs: "followUp" },
			);
		} else if (choice === "Refine the plan") {
			const refinement = await ctx.ui.editor("Refine the plan:", "");
			if (refinement?.trim()) {
				pi.sendMessage(planTodoListMessage, { deliverAs: "followUp" });
				pi.sendUserMessage(refinement.trim(), { deliverAs: "followUp" });
			}
		}
	});

	pi.on("session_start", async (_event, ctx) => {
		if (pi.getFlag("plan") === true) {
			planModeEnabled = true;
		}

		const entries = ctx.sessionManager.getEntries();
		const planModeEntry = entries
			.filter((e: { type: string; customType?: string }) => e.type === "custom" && e.customType === "plan-mode")
			.pop() as { data?: PlanModeState } | undefined;

		if (planModeEntry?.data) {
			planModeEnabled = planModeEntry.data.enabled ?? planModeEnabled;
			todoItems = planModeEntry.data.todos ?? todoItems;
			executionMode = planModeEntry.data.executing ?? executionMode;
			toolsBeforePlanMode = planModeEntry.data.toolsBeforePlanMode ?? toolsBeforePlanMode;
		}

		const isResume = planModeEntry !== undefined;
		if (isResume && executionMode && todoItems.length > 0) {
			let executeIndex = -1;
			for (let i = entries.length - 1; i >= 0; i--) {
				const entry = entries[i] as { type: string; customType?: string };
				if (entry.customType === "plan-mode-execute") {
					executeIndex = i;
					break;
				}
			}

			const messages: AssistantMessage[] = [];
			for (let i = executeIndex + 1; i < entries.length; i++) {
				const entry = entries[i];
				if (entry.type === "message" && "message" in entry && isAssistantMessage(entry.message as AgentMessage)) {
					messages.push(entry.message as AssistantMessage);
				}
			}
			const allText = messages.map(getTextContent).join("\n");
			markCompletedSteps(allText, todoItems);
		}

		if (planModeEnabled) {
			enablePlanModeTools();
		}
		updateStatus(ctx);
	});
}
