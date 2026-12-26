/**
 * AI Hub Phased Virtual Model Router + /preset Command
 *
 * Registers virtual model `ai-hub/auto`:
 * - Classifies each `user` turn's complexity (`low` | `medium` | `high` | `xhigh`) via:
 *   (a) Pi's built-in classifier models (`getAvailableOfType("classifier")` + `classify()`),
 *   (b) optional local AI Hub `POST /api/v1/decisions` (`AI_HUB_DECISION_URL` or
 *       `AI_HUB_PI_HUB_DECISIONS=1` with 1200ms timeout, fail-open on unreachable Hub),
 *   (c) fast deterministic bilingual heuristic fallback.
 * - Routes simple lookups/typos (`low`) directly to a fast model, routine work (`medium`)
 *   with cache preservation, complex architecture/refactoring (`high`) to a strong plan
 *   model, and deep security/concurrency/cross-repo work (`xhigh`) to the strongest plan
 *   model with `xhigh` reasoning.
 * - Re-enters `planning` phase when a new complex (`high`/`xhigh`) user turn arrives,
 *   while preserving prompt cache on `continuation` requests and transitioning once to a
 *   fast model after the first successful edit/write (unless `xhigh`).
 * - Tracks `failedKeys` in `RouterState` (reset on every new `user` turn) so repeated
 *   retries never ping-pong back to already-failed models, and fails over context-overflow
 *   errors to a 1M-context model.
 */

import type { Api, ClassifierChoiceAnswer, Message, Model, ModelThinkingLevel } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext, ModelRoute, ModelRouteRequest } from "@earendil-works/pi-coding-agent";

export type ComplexityTier = "low" | "medium" | "high" | "xhigh";

export interface RouterState {
	phase: "planning" | "implementation";
	provider: string;
	modelId: string;
	complexity?: ComplexityTier;
	failedKeys?: string[];
}

const VIRTUAL_PROVIDER = "ai-hub";
const VIRTUAL_ID = "auto";
const DEFAULT_HUB_DECISION_URL = "http://127.0.0.1:8425/api/v1/decisions";
const HUB_DECISION_TIMEOUT_MS = 1200;
const LONG_CONTEXT_THRESHOLD = 1_000_000;

const EDIT_TOOLS = new Set(["edit", "write"]);
const VALID_COMPLEXITY_TIERS = new Set<ComplexityTier>(["low", "medium", "high", "xhigh"]);

export const QUOTA_ERROR_PATTERN = /429|quota|rate.?limit|overloaded|capacity|exhausted|503|529/i;
export const CONTEXT_OVERFLOW_PATTERN = /context.?length|too.?many.?tokens|token.?limit|overflow/i;

export const PLAN_CANDIDATES: ReadonlyArray<readonly [string, string]> = [
	["google-ai-ultra", "gemini-helium"],
	["google-ai-ultra", "gemini-4-neon"],
	["google-ai-ultra", "gemini-4-carbon"],
	["anthropic", "claude-opus-5-6"],
	["anthropic", "claude-sonnet-5-6"],
	["openai-codex", "gpt-6.3-astra"],
	["deepseek", "deepseek-v4-pro"],
	["google-ai-ultra", "gemini-4-hydrogen"],
	["anthropic", "claude-opus-4-6"],
	["anthropic", "claude-sonnet-4-5"],
	["openai-codex", "gpt-5.6-sol"],
	["local-qwen4", "qwen4-35b-a3b"],
];

export const FAST_CANDIDATES: ReadonlyArray<readonly [string, string]> = [
	["google-ai-ultra", "gemini-3.5-flash-lite"],
	["deepseek", "deepseek-flash"],
	["google-ai-ultra", "gemini-4-hydrogen"],
	["google-ai-ultra", "gemini-4-neon"],
	["google-ai-ultra", "gemini-helium"],
	["anthropic", "claude-sonnet-5-6"],
	["local-qwen4", "qwen4-35b-a3b"],
];

export const LONG_CONTEXT_CANDIDATES: ReadonlyArray<readonly [string, string]> = [
	["google-ai-ultra", "gemini-helium"],
	["google-ai-ultra", "gemini-4-neon"],
	["deepseek", "deepseek-v4-pro"],
	["google-ai-ultra", "gemini-4-carbon"],
	["anthropic", "claude-opus-5-6"],
	["anthropic", "claude-sonnet-5-6"],
	["deepseek", "deepseek-flash"],
	["google-ai-ultra", "gemini-3.5-flash-lite"],
];

const PLAN_KEY_SET = new Set(PLAN_CANDIDATES.map(([provider, id]) => `${provider}/${id}`));

const COMPLEXITY_CRITERIA: Record<ComplexityTier, string> = {
	low: "Trivial lookup, typo fix, formatting, status check, or simple translation.",
	medium: "Routine daily coding, focused bug fix, small edit, explanation, or short script.",
	high: "Architecture design, multi-file refactoring, implementation planning, or root-cause diagnosis.",
	xhigh: "Security audit, concurrency race condition, cross-repo migration, or deep systems debugging.",
};

const EXPLICIT_COMPLEXITY_TAG_PATTERN = /^\s*\[(?:effort[-:\s]*)?(low|medium|high|xhigh)\]\s+/i;

const XHIGH_HEURISTIC_PATTERN = new RegExp(
	[
		"\\b(?:race\\s+condition|deadlock|security\\s+audit|vulnerabilit(?:y|ies)|threat\\s+model|",
		"multi[- ]repo|cross[- ]repo|memory\\s+leak|kernel\\s+panic|consensus|zero[- ]day|",
		"distributed\\s+lock|lock[- ]free|cryptograph\\w*|privilege\\s+escalation|auth\\s+bypass)\\b",
		"|競態|竞态|死鎖|死锁|安全審計|安全审计|漏洞審計|漏洞审计|跨倉|跨仓|跨\\s*repo|記憶體洩漏|內存洩漏|内存泄漏|核心崩潰|内核崩溃",
	].join(""),
	"i",
);

const HIGH_HEURISTIC_PATTERN = new RegExp(
	[
		"\\b(?:architect\\w*|design\\s+plan|implementation\\s+plan|refactor\\w*|root\\s+cause|",
		"diagnos\\w*|trade[- ]?offs?|migration\\s+plan|benchmark\\w*|system\\s+design|",
		"postmortem|post[- ]mortem|deep\\s+dive|spec\\s+review|review\\s+plan|redesign|overhaul)\\b",
		"|架構|架构|規劃|规划|方案|根因|重構|重构|遷移計畫|迁移计划|系統設計|系统设计|深度分析|設計方案|设计方案",
	].join(""),
	"i",
);

const LOW_HEURISTIC_PATTERN = new RegExp(
	[
		"\\b(?:typo|typos|spelling|format(?:ting)?|lint\\s+fix|quick\\s+lookup|one[- ]line|",
		"what\\s+(?:is|are|does)|where\\s+(?:is|are)|how\\s+do\\s+i|list\\s+files|git\\s+status|",
		"translate|explain\\s+briefly|summarize\\s+briefly|check\\s+version|rename\\s+variable)\\b",
		"|錯別字|错别字|拼寫|拼写|格式化|查一下|查看|什麼是|什么是|在哪裡|在哪里|翻譯|翻译|簡單解釋|简单解释|簡短總結|简短总结",
	].join(""),
	"i",
);

function isTruthyEnv(value: string | undefined): boolean {
	if (!value) return false;
	return ["1", "true", "yes", "on"].includes(value.trim().toLowerCase());
}

function modelKey(model: { provider: string; id: string }): string {
	return `${model.provider}/${model.id}`;
}

function isComplexityTier(value: unknown): value is ComplexityTier {
	return typeof value === "string" && VALID_COMPLEXITY_TIERS.has(value as ComplexityTier);
}

function getPhysicalModels(ctx: ExtensionContext): Model<Api>[] {
	return ctx.modelRegistry
		.getAvailable()
		.filter((model) => model.provider !== VIRTUAL_PROVIDER && ctx.modelRegistry.hasConfiguredAuth(model));
}

function findAuthenticatedModel(ctx: ExtensionContext, provider: string, modelId: string): Model<Api> | undefined {
	if (provider === VIRTUAL_PROVIDER) return undefined;
	const found = ctx.modelRegistry.find(provider, modelId);
	if (!found || !ctx.modelRegistry.hasConfiguredAuth(found)) return undefined;
	return found;
}

export function pickFromCandidates(
	available: readonly Model<Api>[],
	candidates: ReadonlyArray<readonly [string, string]>,
	excludeKeys?: ReadonlySet<string>,
	preferDifferentProvider?: string,
): Model<Api> | undefined {
	const excluded = excludeKeys ?? new Set<string>();
	const byKey = new Map<string, Model<Api>>();
	for (const model of available) {
		byKey.set(modelKey(model), model);
	}

	if (preferDifferentProvider) {
		for (const [provider, id] of candidates) {
			const key = `${provider}/${id}`;
			if (excluded.has(key) || provider === preferDifferentProvider) continue;
			const found = byKey.get(key);
			if (found) return found;
		}
	}

	for (const [provider, id] of candidates) {
		const key = `${provider}/${id}`;
		if (excluded.has(key)) continue;
		const found = byKey.get(key);
		if (found) return found;
	}

	if (preferDifferentProvider) {
		const diff = available.find((m) => !excluded.has(modelKey(m)) && m.provider !== preferDifferentProvider);
		if (diff) return diff;
	}

	const remaining = available.find((m) => !excluded.has(modelKey(m)));
	if (remaining) return remaining;
	return excluded.size === 0 ? available[0] : undefined;
}

export function pickLongContextFallback(
	available: readonly Model<Api>[],
	excludeKeys: ReadonlySet<string>,
	failedModel: Model<Api>,
): Model<Api> | undefined {
	const untried = available.filter((m) => !excludeKeys.has(modelKey(m)));
	if (untried.length === 0) return undefined;

	const failedCtx = failedModel.contextWindow ?? 0;
	const longContextModels = untried.filter((m) => (m.contextWindow ?? 0) >= LONG_CONTEXT_THRESHOLD);
	if (longContextModels.length > 0) {
		const preferred = pickFromCandidates(longContextModels, LONG_CONTEXT_CANDIDATES);
		if (preferred) return preferred;
		return [...longContextModels].sort((a, b) => (b.contextWindow ?? 0) - (a.contextWindow ?? 0))[0];
	}

	// If catalog entries omit contextWindow (e.g. minimal mocks), still prefer known 1M candidates.
	const preferredById = pickFromCandidates(untried, LONG_CONTEXT_CANDIDATES);
	if (preferredById && LONG_CONTEXT_CANDIDATES.some(([p, id]) => p === preferredById.provider && id === preferredById.id)) {
		return preferredById;
	}

	const larger = untried
		.filter((m) => (m.contextWindow ?? 0) > failedCtx)
		.sort((a, b) => (b.contextWindow ?? 0) - (a.contextWindow ?? 0));
	if (larger.length > 0) return larger[0];

	return preferredById;
}

function lastUserText(messages: readonly Message[]): string {
	for (let i = messages.length - 1; i >= 0; i--) {
		const msg = messages[i];
		if (msg.role !== "user") continue;
		if (typeof msg.content === "string") return msg.content;
		if (Array.isArray(msg.content)) {
			return msg.content
				.flatMap((block) => (block && block.type === "text" && typeof block.text === "string" ? [block.text] : []))
				.join("\n");
		}
		return "";
	}
	return "";
}

function editedThisTurn(messages: readonly Message[]): boolean {
	let lastUser = -1;
	for (let i = messages.length - 1; i >= 0; i--) {
		if (messages[i].role === "user") {
			lastUser = i;
			break;
		}
	}
	return messages
		.slice(lastUser + 1)
		.some((message) => message.role === "toolResult" && EDIT_TOOLS.has(message.toolName) && !message.isError);
}

export function classifyComplexityHeuristic(prompt: string): ComplexityTier {
	const text = (prompt ?? "").trim();
	if (!text) return "medium";

	const explicitTag = text.match(EXPLICIT_COMPLEXITY_TAG_PATTERN);
	if (explicitTag) {
		const tier = explicitTag[1].toLowerCase();
		if (isComplexityTier(tier)) return tier;
	}

	if (text.length >= 16_000 || XHIGH_HEURISTIC_PATTERN.test(text)) {
		return "xhigh";
	}
	if (text.length >= 4_000 || HIGH_HEURISTIC_PATTERN.test(text)) {
		return "high";
	}
	if (text.length <= 280 && LOW_HEURISTIC_PATTERN.test(text)) {
		return "low";
	}
	return "medium";
}

function pickChoiceTier(answer: ClassifierChoiceAnswer | undefined): ComplexityTier | undefined {
	if (!answer || answer.type !== "choice") return undefined;
	const direct = typeof answer.choice === "string" ? answer.choice.trim().toLowerCase() : "";
	if (isComplexityTier(direct) && (answer.confidence === undefined || answer.confidence >= 0.4)) {
		return direct;
	}
	if (answer.probabilities && typeof answer.probabilities === "object") {
		let bestTier: ComplexityTier | undefined;
		let bestProb = -1;
		for (const [k, prob] of Object.entries(answer.probabilities)) {
			const normalized = k.trim().toLowerCase();
			if (isComplexityTier(normalized) && typeof prob === "number" && prob > bestProb) {
				bestProb = prob;
				bestTier = normalized;
			}
		}
		if (bestTier && bestProb >= 0.4) return bestTier;
	}
	return undefined;
}

async function classifyViaPiClassifier(
	prompt: string,
	request: ModelRouteRequest<RouterState>,
	ctx: ExtensionContext,
): Promise<ComplexityTier | undefined> {
	const registry = ctx.modelRegistry;
	if (typeof registry.getAvailableOfType !== "function" || typeof registry.classify !== "function") {
		return undefined;
	}
	try {
		const classifiers = await registry.getAvailableOfType("classifier");
		if (!Array.isArray(classifiers) || classifiers.length === 0) {
			return undefined;
		}
		const result = await registry.classify(
			classifiers[0],
			{
				state: { prompt: prompt.slice(0, 12_000) },
				questions: {
					complexity: {
						type: "choice",
						instructions: "Select the engineering complexity tier for the user's request in `prompt`.",
						criteria: COMPLEXITY_CRITERIA,
					},
				},
			},
			{ signal: request.signal },
		);
		if (result?.stopReason !== "stop") return undefined;
		const answer = result.answers?.complexity;
		return answer?.type === "choice" ? pickChoiceTier(answer) : undefined;
	} catch {
		return undefined;
	}
}

function resolveHubDecisionUrl(): string | undefined {
	const explicit = process.env.AI_HUB_DECISION_URL?.trim();
	if (explicit) return explicit;
	if (isTruthyEnv(process.env.AI_HUB_PI_HUB_DECISIONS)) {
		return DEFAULT_HUB_DECISION_URL;
	}
	return undefined;
}

function createTimeoutSignal(timeoutMs: number, parentSignal?: AbortSignal): { signal: AbortSignal; cleanup: () => void } {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(new Error("timeout")), timeoutMs);
	const onParentAbort = () => controller.abort(parentSignal?.reason);
	if (parentSignal) {
		if (parentSignal.aborted) {
			clearTimeout(timer);
			controller.abort(parentSignal.reason);
		} else {
			parentSignal.addEventListener("abort", onParentAbort, { once: true });
		}
	}
	return {
		signal: controller.signal,
		cleanup: () => {
			clearTimeout(timer);
			parentSignal?.removeEventListener("abort", onParentAbort);
		},
	};
}

async function classifyViaHubDecisions(
	prompt: string,
	request: ModelRouteRequest<RouterState>,
): Promise<ComplexityTier | undefined> {
	const url = resolveHubDecisionUrl();
	if (!url || typeof fetch !== "function") return undefined;

	const headers: Record<string, string> = { "Content-Type": "application/json" };
	const token = process.env.AI_HUB_WEB_TOKEN?.trim();
	if (token) {
		headers["X-AI-Hub-Token"] = token;
	}

	const { signal, cleanup } = createTimeoutSignal(HUB_DECISION_TIMEOUT_MS, request.signal);
	try {
		const resp = await fetch(url, {
			method: "POST",
			headers,
			body: JSON.stringify({
				input: prompt.slice(0, 12_000),
				questions: {
					complexity: {
						type: "choice",
						instructions: "Select the engineering complexity tier for this prompt.",
						criteria: COMPLEXITY_CRITERIA,
					},
				},
			}),
			signal,
		});
		if (!resp.ok) return undefined;
		const data = (await resp.json()) as {
			answers?: { complexity?: { choice?: string; confidence?: number; probabilities?: Record<string, number> } };
		};
		const ans = data?.answers?.complexity;
		if (!ans) return undefined;
		const choice = typeof ans.choice === "string" ? ans.choice.trim().toLowerCase() : "";
		const confidence = typeof ans.confidence === "number" ? ans.confidence : 1;
		if (isComplexityTier(choice) && confidence >= 0.5) {
			return choice;
		}
		return undefined;
	} catch {
		return undefined;
	} finally {
		cleanup();
	}
}

export async function classifyComplexity(
	prompt: string,
	request: ModelRouteRequest<RouterState>,
	ctx: ExtensionContext,
): Promise<ComplexityTier> {
	const text = (prompt ?? "").trim();
	if (!text) return "medium";

	const explicitTag = text.match(EXPLICIT_COMPLEXITY_TAG_PATTERN);
	if (explicitTag) {
		const tier = explicitTag[1].toLowerCase();
		if (isComplexityTier(tier)) return tier;
	}

	const fromPi = await classifyViaPiClassifier(text, request, ctx);
	if (fromPi) return fromPi;

	const fromHub = await classifyViaHubDecisions(text, request);
	if (fromHub) return fromHub;

	return classifyComplexityHeuristic(text);
}

function sameState(a: RouterState | undefined, b: RouterState): boolean {
	if (!a) return false;
	const aFailed = a.failedKeys ?? [];
	const bFailed = b.failedKeys ?? [];
	if (aFailed.length !== bFailed.length) return false;
	for (let i = 0; i < aFailed.length; i++) {
		if (aFailed[i] !== bFailed[i]) return false;
	}
	return (
		a.phase === b.phase &&
		a.provider === b.provider &&
		a.modelId === b.modelId &&
		a.complexity === b.complexity
	);
}

function thinkingForState(state: RouterState, requested: ModelThinkingLevel): ModelThinkingLevel {
	if (state.complexity === "xhigh" || requested === "xhigh") {
		return state.phase === "implementation" && state.complexity !== "xhigh" ? "high" : "xhigh";
	}
	if (state.phase === "implementation") {
		return state.complexity === "low" ? "low" : "medium";
	}
	if (state.complexity === "high") return "high";
	if (state.complexity === "low") return "low";
	return requested === "low" ? "low" : requested;
}

export default function aiHubRouterExtension(pi: ExtensionAPI): void {
	pi.registerVirtualModel<RouterState>({
		provider: VIRTUAL_PROVIDER,
		id: VIRTUAL_ID,
		name: "AI Hub Auto (Phased + Smart Failover)",
		thinkingLevels: ["low", "medium", "high", "xhigh"],
		contextWindow: 1_048_576,
		maxTokens: 65_536,
		async route(request: ModelRouteRequest<RouterState>, ctx: ExtensionContext): Promise<ModelRoute<RouterState>> {
			const available = getPhysicalModels(ctx);
			if (available.length === 0) {
				throw new Error("No authenticated physical models available for ai-hub/auto");
			}

			const planModel = pickFromCandidates(available, PLAN_CANDIDATES) ?? available[0];
			const fastModel = pickFromCandidates(available, FAST_CANDIDATES) ?? planModel;

			if (request.reason === "direct") {
				return { model: fastModel, thinkingLevel: "low" };
			}

			if (request.reason === "retry") {
				if (!request.failed) {
					const fallbackState: RouterState = request.state ?? {
						phase: "planning",
						provider: planModel.provider,
						modelId: planModel.id,
						failedKeys: [],
					};
					const active = findAuthenticatedModel(ctx, fallbackState.provider, fallbackState.modelId) ?? planModel;
					return { model: active, thinkingLevel: request.thinkingLevel, state: request.state ?? fallbackState };
				}

				const errText = request.failed.message?.errorMessage ?? "";
				const failedModel = request.failed.model;
				const failedKey = modelKey(failedModel);
				const prevFailed = Array.isArray(request.state?.failedKeys) ? request.state.failedKeys : [];
				const nextFailedKeys = prevFailed.includes(failedKey) ? prevFailed : [...prevFailed, failedKey];
				const failedSet = new Set(nextFailedKeys);

				if (CONTEXT_OVERFLOW_PATTERN.test(errText)) {
					const backup = pickLongContextFallback(available, failedSet, failedModel);
					if (backup) {
						const nextState: RouterState = {
							phase: request.state?.phase ?? "planning",
							provider: backup.provider,
							modelId: backup.id,
							complexity: request.state?.complexity,
							failedKeys: nextFailedKeys,
						};
						return {
							model: backup,
							thinkingLevel: request.failed.thinkingLevel ?? request.thinkingLevel,
							state: nextState,
						};
					}
					const exhaustedState: RouterState = {
						phase: request.state?.phase ?? "planning",
						provider: failedModel.provider,
						modelId: failedModel.id,
						complexity: request.state?.complexity,
						failedKeys: nextFailedKeys,
					};
					return {
						model: failedModel,
						thinkingLevel: request.failed.thinkingLevel ?? request.thinkingLevel,
						state: sameState(request.state, exhaustedState) ? request.state : exhaustedState,
					};
				}

				if (QUOTA_ERROR_PATTERN.test(errText)) {
					const candidateList =
						request.state?.phase === "implementation"
							? [...FAST_CANDIDATES, ...PLAN_CANDIDATES]
							: [...PLAN_CANDIDATES, ...FAST_CANDIDATES];
					const backup = pickFromCandidates(available, candidateList, failedSet, failedModel.provider);
					if (backup) {
						const nextState: RouterState = {
							phase: request.state?.phase ?? "planning",
							provider: backup.provider,
							modelId: backup.id,
							complexity: request.state?.complexity,
							failedKeys: nextFailedKeys,
						};
						return {
							model: backup,
							thinkingLevel: request.failed.thinkingLevel ?? request.thinkingLevel,
							state: nextState,
						};
					}
					const exhaustedState: RouterState = {
						phase: request.state?.phase ?? "planning",
						provider: failedModel.provider,
						modelId: failedModel.id,
						complexity: request.state?.complexity,
						failedKeys: nextFailedKeys,
					};
					return {
						model: failedModel,
						thinkingLevel: request.failed.thinkingLevel ?? request.thinkingLevel,
						state: sameState(request.state, exhaustedState) ? request.state : exhaustedState,
					};
				}

				return {
					model: failedModel,
					thinkingLevel: request.failed.thinkingLevel ?? request.thinkingLevel,
					state: request.state,
				};
			}

			if (request.reason === "user") {
				const promptText = lastUserText(request.messages);
				const complexity = await classifyComplexity(promptText, request, ctx);
				const prevState = request.state;

				let targetPhase: RouterState["phase"];
				let targetModel: Model<Api>;
				let targetThinking: ModelThinkingLevel;

				if (complexity === "xhigh") {
					targetPhase = "planning";
					targetModel = planModel;
					targetThinking = "xhigh";
				} else if (complexity === "high") {
					targetPhase = "planning";
					const currentPlan =
						prevState?.phase === "planning"
							? findAuthenticatedModel(ctx, prevState.provider, prevState.modelId)
							: undefined;
					targetModel = currentPlan && PLAN_KEY_SET.has(modelKey(currentPlan)) ? currentPlan : planModel;
					targetThinking = request.thinkingLevel === "xhigh" ? "xhigh" : "high";
				} else if (complexity === "low") {
					targetPhase = "implementation";
					targetModel = fastModel;
					targetThinking = "low";
				} else {
					// medium complexity: preserve active phase/model cache when available
					if (prevState?.phase === "implementation") {
						targetPhase = "implementation";
						targetModel = findAuthenticatedModel(ctx, prevState.provider, prevState.modelId) ?? fastModel;
						targetThinking = request.thinkingLevel === "xhigh" ? "high" : "medium";
					} else if (prevState?.phase === "planning") {
						targetPhase = "planning";
						targetModel = findAuthenticatedModel(ctx, prevState.provider, prevState.modelId) ?? planModel;
						targetThinking = request.thinkingLevel === "low" ? "low" : "medium";
					} else {
						const prev = request.previous?.model;
						targetPhase = "planning";
						targetModel =
							prev && prev.provider !== VIRTUAL_PROVIDER && ctx.modelRegistry.hasConfiguredAuth(prev)
								? prev
								: planModel;
						targetThinking =
							request.thinkingLevel === "low"
								? "low"
								: request.thinkingLevel === "xhigh"
									? "xhigh"
									: "medium";
					}
				}

				const candidateState: RouterState = {
					phase: targetPhase,
					provider: targetModel.provider,
					modelId: targetModel.id,
					complexity,
					failedKeys: [],
				};
				return {
					model: targetModel,
					thinkingLevel: targetThinking,
					state: sameState(prevState, candidateState) ? prevState : candidateState,
				};
			}

			// Continuation requests: preserve prompt cache, with one-time handoff after first edit/write.
			let state = request.state;
			if (!state) {
				const prev = request.previous?.model;
				const initial =
					prev && prev.provider !== VIRTUAL_PROVIDER && ctx.modelRegistry.hasConfiguredAuth(prev)
						? prev
						: planModel;
				state = { phase: "planning", provider: initial.provider, modelId: initial.id, failedKeys: [] };
				return { model: initial, thinkingLevel: request.thinkingLevel, state };
			}

			if (
				state.phase === "planning" &&
				request.thinkingLevel !== "xhigh" &&
				state.complexity !== "xhigh" &&
				editedThisTurn(request.messages) &&
				modelKey(fastModel) !== `${state.provider}/${state.modelId}`
			) {
				const nextState: RouterState = {
					phase: "implementation",
					provider: fastModel.provider,
					modelId: fastModel.id,
					complexity: state.complexity,
					failedKeys: state.failedKeys ?? [],
				};
				return { model: fastModel, thinkingLevel: "medium", state: nextState };
			}

			const active =
				findAuthenticatedModel(ctx, state.provider, state.modelId) ??
				(request.previous?.model &&
				request.previous.model.provider !== VIRTUAL_PROVIDER &&
				ctx.modelRegistry.hasConfiguredAuth(request.previous.model)
					? request.previous.model
					: state.phase === "implementation"
						? fastModel
						: planModel);

			const stickyThinking =
				request.previous?.model && modelKey(request.previous.model) === modelKey(active) && request.previous.thinkingLevel
					? request.previous.thinkingLevel
					: thinkingForState(state, request.thinkingLevel);

			return {
				model: active,
				thinkingLevel: stickyThinking,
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
				const model =
					ctx.modelRegistry.find("local-qwen4", "qwen4-35b-a3b") ??
					available.find((m) => m.provider === "llama.cpp");
				if (!model) {
					ctx.ui.notify("No local model provider (local-qwen4 or llama.cpp) is configured on this host.", "warning");
					return;
				}
				if (await pi.setModel(model)) {
					pi.setThinkingLevel("medium");
					ctx.ui.notify(`Preset: local (${model.provider}/${model.id} • medium)`, "info");
				}
				return;
			}
			ctx.ui.notify(`Unknown preset "${selected}". Expected: ${choices.join(", ")}`, "warning");
		},
	});
}
