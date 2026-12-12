/**
 * AI Hub Phased Virtual Model Router + /preset Command
 *
 * Registers virtual model `ai-hub/auto`:
 * - Plans and explores on the strongest available physical model.
 * - Transitions once to a fast model after the first successful edit/write tool result
 *   (unless thinking level is `xhigh`, where maximum reasoning stays active).
 * - Routes compaction / direct summary calls (`reason === "direct"`) to the fast model.
 * - On transient quota/rate-limit retries (`429`, overloaded, capacity), automatically
 *   fails over to another available provider/model within the same session.
 */

import type { Api, Message, Model } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext, ModelRoute, ModelRouteRequest } from "@earendil-works/pi-coding-agent";

interface RouterState {
	phase: "planning" | "implementation";
	provider: string;
	modelId: string;
}

const VIRTUAL_PROVIDER = "ai-hub";
const VIRTUAL_ID = "auto";
const EDIT_TOOLS = new Set(["edit", "write"]);
const QUOTA_ERROR_PATTERN = /429|quota|rate.?limit|overloaded|capacity|exhausted|503|529/i;

const PLAN_CANDIDATES: ReadonlyArray<readonly [string, string]> = [
	["google-ai-ultra", "gemini-4-neon"],
	["google-ai-ultra", "gemini-4-carbon"],
	["anthropic", "claude-opus-4-6"],
	["anthropic", "claude-sonnet-4-5"],
	["openai-codex", "gpt-5.6-sol"],
	["deepseek", "deepseek-v4-pro"],
	["google-ai-ultra", "gemini-4-hydrogen"],
	["local-qwen4", "qwen4-35b-a3b"],
];

const FAST_CANDIDATES: ReadonlyArray<readonly [string, string]> = [
	["google-ai-ultra", "gemini-3.5-flash-lite"],
	["deepseek", "deepseek-flash"],
	["google-ai-ultra", "gemini-4-neon"],
	["local-qwen4", "qwen4-35b-a3b"],
];

function getPhysicalModels(ctx: ExtensionContext): Model<Api>[] {
	return ctx.modelRegistry
		.getAvailable()
		.filter((model) => model.provider !== VIRTUAL_PROVIDER && ctx.modelRegistry.hasConfiguredAuth(model));
}

function pickFromCandidates(
	available: readonly Model<Api>[],
	candidates: ReadonlyArray<readonly [string, string]>,
	excludeKey?: string,
	preferDifferentProvider?: string,
): Model<Api> | undefined {
	const byKey = new Map<string, Model<Api>>();
	for (const model of available) {
		byKey.set(`${model.provider}/${model.id}`, model);
	}

	if (preferDifferentProvider) {
		for (const [provider, id] of candidates) {
			const key = `${provider}/${id}`;
			if (key === excludeKey || provider === preferDifferentProvider) continue;
			const found = byKey.get(key);
			if (found) return found;
		}
	}

	for (const [provider, id] of candidates) {
		const key = `${provider}/${id}`;
		if (key === excludeKey) continue;
		const found = byKey.get(key);
		if (found) return found;
	}

	if (preferDifferentProvider) {
		const diff = available.find((m) => `${m.provider}/${m.id}` !== excludeKey && m.provider !== preferDifferentProvider);
		if (diff) return diff;
	}

	return available.find((m) => `${m.provider}/${m.id}` !== excludeKey) ?? available[0];
}

function editedThisTurn(messages: readonly Message[]): boolean {
	const lastUser = messages.findLastIndex((message) => message.role === "user");
	return messages
		.slice(lastUser + 1)
		.some((message) => message.role === "toolResult" && EDIT_TOOLS.has(message.toolName) && !message.isError);
}

export default function aiHubRouterExtension(pi: ExtensionAPI): void {
	pi.registerVirtualModel<RouterState>({
		provider: VIRTUAL_PROVIDER,
		id: VIRTUAL_ID,
		name: "AI Hub Auto (Phased + Failover)",
		thinkingLevels: ["low", "medium", "high", "xhigh"],
		contextWindow: 1_000_000,
		maxTokens: 65_536,
		route(request: ModelRouteRequest<RouterState>, ctx: ExtensionContext): ModelRoute<RouterState> {
			const available = getPhysicalModels(ctx);
			if (available.length === 0) {
				throw new Error("No authenticated physical models available for ai-hub/auto");
			}

			const planModel = pickFromCandidates(available, PLAN_CANDIDATES) ?? available[0];
			const fastModel = pickFromCandidates(available, FAST_CANDIDATES) ?? planModel;

			if (request.reason === "direct") {
				return { model: fastModel, thinkingLevel: "low" };
			}

			if (request.reason === "retry" && request.failed) {
				const errText = request.failed.message.errorMessage ?? "";
				const failedModel = request.failed.model;
				if (QUOTA_ERROR_PATTERN.test(errText)) {
					const failedKey = `${failedModel.provider}/${failedModel.id}`;
					const backup = pickFromCandidates(
						available,
						[...PLAN_CANDIDATES, ...FAST_CANDIDATES],
						failedKey,
						failedModel.provider,
					);
					if (backup) {
						return {
							model: backup,
							thinkingLevel: request.thinkingLevel,
							state: {
								phase: request.state?.phase ?? "planning",
								provider: backup.provider,
								modelId: backup.id,
							},
						};
					}
				}
				return {
					model: failedModel,
					thinkingLevel: request.failed.thinkingLevel ?? request.thinkingLevel,
					state: request.state,
				};
			}

			let state = request.state;
			if (!state) {
				const prev = request.previous?.model;
				const initial =
					prev && prev.provider !== VIRTUAL_PROVIDER && ctx.modelRegistry.hasConfiguredAuth(prev)
						? prev
						: planModel;
				state = { phase: "planning", provider: initial.provider, modelId: initial.id };
				return { model: initial, thinkingLevel: request.thinkingLevel, state };
			}

			if (
				state.phase === "planning" &&
				request.thinkingLevel !== "xhigh" &&
				editedThisTurn(request.messages) &&
				`${fastModel.provider}/${fastModel.id}` !== `${state.provider}/${state.modelId}`
			) {
				const nextState: RouterState = {
					phase: "implementation",
					provider: fastModel.provider,
					modelId: fastModel.id,
				};
				return { model: fastModel, thinkingLevel: "medium", state: nextState };
			}

			const active =
				ctx.modelRegistry.find(state.provider, state.modelId) ??
				(state.phase === "implementation" ? fastModel : planModel);
			return {
				model: active,
				thinkingLevel: state.phase === "implementation" && request.thinkingLevel !== "xhigh" ? "medium" : request.thinkingLevel,
				state,
			};
		},
	});

	pi.registerCommand("preset", {
		description: "Switch AI Hub model/thinking preset: architect | fast | local | auto",
		handler: async (args, ctx) => {
			const name = args.trim().toLowerCase();
			const choices = ["architect", "fast", "local", "auto"];
			const selected =
				name ||
				(ctx.hasUI ? await ctx.ui.select("Select AI Hub preset", choices) : undefined);
			if (!selected) return;

			if (selected === "auto") {
				const model = ctx.modelRegistry.find(VIRTUAL_PROVIDER, VIRTUAL_ID);
				if (model && (await pi.setModel(model))) {
					pi.setThinkingLevel("high");
					ctx.ui.notify("Preset: auto (ai-hub/auto • high)", "info");
				}
				return;
			}

			const available = getPhysicalModels(ctx);
			if (selected === "architect") {
				const model = pickFromCandidates(available, PLAN_CANDIDATES);
				if (model && (await pi.setModel(model))) {
					pi.setThinkingLevel("xhigh");
					ctx.ui.notify(`Preset: architect (${model.provider}/${model.id} • xhigh)`, "info");
				}
				return;
			}
			if (selected === "fast") {
				const model = pickFromCandidates(available, FAST_CANDIDATES);
				if (model && (await pi.setModel(model))) {
					pi.setThinkingLevel("low");
					ctx.ui.notify(`Preset: fast (${model.provider}/${model.id} • low)`, "info");
				}
				return;
			}
			if (selected === "local") {
				const model = ctx.modelRegistry.find("local-qwen4", "qwen4-35b-a3b");
				if (!model) {
					ctx.ui.notify("Local Qwen4 provider is not configured on this host.", "warning");
					return;
				}
				if (await pi.setModel(model)) {
					pi.setThinkingLevel("medium");
					ctx.ui.notify("Preset: local (local-qwen4/qwen4-35b-a3b • medium)", "info");
				}
				return;
			}
			ctx.ui.notify(`Unknown preset "${selected}". Expected: ${choices.join(", ")}`, "warning");
		},
	});
}
