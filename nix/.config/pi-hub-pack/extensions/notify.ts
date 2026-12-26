/**
 * Terminal Notify + Session Auto-Naming + Optional Hub Push Extension
 *
 * 1. Emits native terminal notifications (OSC 777 for Ghostty/iTerm2/WezTerm,
 *    OSC 99 for Kitty) when an interactive Pi run settles. Strictly skipped in
 *    non-TUI / piped / JSON / RPC modes so stdout streams stay 100% clean.
 * 2. Tracks turn duration (`agent_start` -> `agent_settled`); when a non-aborted
 *    run lasts >= `AI_HUB_PI_NOTIFY_MIN_SEC` (default 60s; 0 disables Hub push)
 *    and `AI_HUB_NOTIFY_URL` (or `AI_HUB_PI_HUB_NOTIFY=1` -> loopback
 *    `http://127.0.0.1:8425/api/v1/notify`) is configured, fires a non-blocking
 *    HTTP POST with a short timeout (<= 1500ms) that never throws or writes to stdout.
 * 3. Auto-sets a concise Pi session display name via `pi.setSessionName(...)`
 *    after the first user turn if no session name is set yet.
 */

import { basename } from "node:path";
import type { ExtensionAPI, ExtensionContext, SessionEntry } from "@earendil-works/pi-coding-agent";

const DEFAULT_NOTIFY_MIN_SEC = 60;
const DEFAULT_HUB_NOTIFY_URL = "http://127.0.0.1:8425/api/v1/notify";
const HUB_NOTIFY_TIMEOUT_MS = 1500;
const MAX_SESSION_NAME_LEN = 48;

function isTruthyEnv(value: string | undefined): boolean {
	if (!value) return false;
	return ["1", "true", "yes", "on"].includes(value.trim().toLowerCase());
}

function sanitizeOscText(text: string): string {
	return text.replace(/[\x00-\x1f\x7f;]/g, " ").replace(/\s+/g, " ").trim();
}

function notifyOSC777(title: string, body: string): void {
	process.stdout.write(`\x1b]777;notify;${sanitizeOscText(title)};${sanitizeOscText(body)}\x07`);
}

function notifyOSC99(title: string, body: string): void {
	const safeTitle = sanitizeOscText(title);
	const safeBody = sanitizeOscText(body);
	process.stdout.write(`\x1b]99;i=1:d=0;${safeTitle}\x1b\\`);
	process.stdout.write(`\x1b]99;i=1:p=body;${safeBody}\x1b\\`);
}

export function deriveSessionTitle(rawPrompt: string): string | undefined {
	if (!rawPrompt) return undefined;
	// Remove fenced code blocks, leading effort tags, markdown heading prefixes, and slash-command boilerplate.
	let cleaned = rawPrompt
		.replace(/```[\s\S]*?```/g, " ")
		.replace(/^\s*\[(?:effort[-:\s]*)?(?:low|medium|high|xhigh)\]\s*/i, "")
		.trim();
	if (!cleaned) return undefined;

	const firstLine =
		cleaned
			.split(/\r?\n/)
			.map((line) => line.replace(/^#+\s*/, "").trim())
			.find((line) => line.length > 0) ?? "";
	if (!firstLine) return undefined;

	cleaned = firstLine
		.replace(/^(?:please|can you|could you|help me(?: to)?|i need you to)\s+/i, "")
		.replace(/\s+/g, " ")
		.trim();
	if (!cleaned) return undefined;

	if (cleaned.length <= MAX_SESSION_NAME_LEN) {
		return cleaned;
	}
	const cut = cleaned.slice(0, MAX_SESSION_NAME_LEN - 1);
	const lastSpace = cut.lastIndexOf(" ");
	const trimmed = lastSpace >= Math.floor(MAX_SESSION_NAME_LEN * 0.5) ? cut.slice(0, lastSpace) : cut;
	return `${trimmed.replace(/[,:;.\s]+$/, "")}…`;
}

function extractFirstUserPromptFromBranch(entries: readonly SessionEntry[] | undefined): string | undefined {
	if (!Array.isArray(entries)) return undefined;
	for (const entry of entries) {
		if (entry.type !== "message" || entry.message?.role !== "user") continue;
		const content = entry.message.content;
		if (typeof content === "string" && content.trim()) return content;
		if (Array.isArray(content)) {
			const text = content
				.flatMap((part) => (part && part.type === "text" && typeof part.text === "string" ? [part.text] : []))
				.join("\n")
				.trim();
			if (text) return text;
		}
	}
	return undefined;
}

export function resolveHubNotifyConfig(env: NodeJS.ProcessEnv = process.env): {
	url?: string;
	minSec: number;
	token?: string;
} {
	const rawMin = env.AI_HUB_PI_NOTIFY_MIN_SEC;
	let minSec = DEFAULT_NOTIFY_MIN_SEC;
	if (rawMin !== undefined && rawMin.trim() !== "") {
		const parsed = Number(rawMin);
		minSec = Number.isFinite(parsed) ? parsed : DEFAULT_NOTIFY_MIN_SEC;
	}
	if (minSec <= 0) {
		return { url: undefined, minSec: 0 };
	}

	const explicitUrl = env.AI_HUB_NOTIFY_URL?.trim();
	const url = explicitUrl || (isTruthyEnv(env.AI_HUB_PI_HUB_NOTIFY) ? DEFAULT_HUB_NOTIFY_URL : undefined);
	const token = env.AI_HUB_WEB_TOKEN?.trim() || undefined;
	return { url, minSec, token };
}

function fireHubNotification(
	url: string,
	payload: Record<string, unknown>,
	token?: string,
): void {
	if (typeof fetch !== "function") return;
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), HUB_NOTIFY_TIMEOUT_MS);
	if (typeof timer.unref === "function") {
		timer.unref();
	}
	const headers: Record<string, string> = { "Content-Type": "application/json" };
	if (token) {
		headers["X-AI-Hub-Token"] = token;
	}
	void fetch(url, {
		method: "POST",
		headers,
		body: JSON.stringify(payload),
		signal: controller.signal,
	})
		.catch(() => {
			// Fire-and-forget: never throw or write diagnostics to stdout.
		})
		.finally(() => {
			clearTimeout(timer);
		});
}

export default function notifyExtension(pi: ExtensionAPI): void {
	let runStartedAt: number | null = null;
	let firstUserPrompt: string | undefined;

	function maybeAutoSetSessionName(ctx: ExtensionContext): void {
		if (typeof pi.setSessionName !== "function") return;
		const existing =
			(typeof pi.getSessionName === "function" ? pi.getSessionName() : undefined) ??
			ctx.sessionManager?.getSessionName?.();
		if (existing && existing.trim()) return;

		const candidatePrompt =
			firstUserPrompt ?? extractFirstUserPromptFromBranch(ctx.sessionManager?.getBranch?.());
		if (!candidatePrompt) return;

		const title = deriveSessionTitle(candidatePrompt);
		if (!title) return;
		try {
			pi.setSessionName(title);
		} catch {
			// Best-effort naming; never interfere with session lifecycle.
		}
	}

	pi.on("session_start", async (event) => {
		if (event.reason === "new" || event.reason === "resume" || event.reason === "fork") {
			runStartedAt = null;
			firstUserPrompt = undefined;
		}
	});

	pi.on("before_agent_start", async (event) => {
		if (!firstUserPrompt && event.messageType === "user" && typeof event.prompt === "string" && event.prompt.trim()) {
			firstUserPrompt = event.prompt;
		}
	});

	pi.on("agent_start", async () => {
		runStartedAt = Date.now();
	});

	pi.on("turn_end", async (_event, ctx) => {
		maybeAutoSetSessionName(ctx);
	});

	pi.on("agent_settled", async (event, ctx) => {
		const elapsedSec = runStartedAt !== null ? Math.max(0, (Date.now() - runStartedAt) / 1000) : 0;
		runStartedAt = null;

		maybeAutoSetSessionName(ctx);

		if (event.aborted) return;

		const sessionName =
			(typeof pi.getSessionName === "function" ? pi.getSessionName() : undefined) ??
			ctx.sessionManager?.getSessionName?.();
		const repoLabel = ctx.cwd ? basename(ctx.cwd) : "Pi";

		// 1. Optional non-blocking Hub push notification for long-running turns.
		const hubCfg = resolveHubNotifyConfig();
		if (hubCfg.url && hubCfg.minSec > 0 && elapsedSec >= hubCfg.minSec) {
			const roundedSec = Math.round(elapsedSec);
			fireHubNotification(
				hubCfg.url,
				{
					source: "pi",
					event: "agent_settled",
					title: sessionName ? `Pi: ${sessionName}` : `Pi (${repoLabel})`,
					body: `Ready for input (${roundedSec}s)`,
					sessionName: sessionName ?? null,
					sessionId: ctx.sessionManager?.getSessionId?.() ?? null,
					cwd: ctx.cwd,
					durationSec: Number(elapsedSec.toFixed(2)),
				},
				hubCfg.token,
			);
		}

		// 2. Native terminal notification — strictly TUI + TTY only so JSON/RPC stdout stays clean.
		if (!ctx.hasUI || ctx.mode !== "tui" || !process.stdout.isTTY) {
			return;
		}
		const title = sessionName ? `Pi · ${sessionName}` : "Pi";
		const body = "Ready for input";
		if (process.env.KITTY_WINDOW_ID) {
			notifyOSC99(title, body);
		} else {
			notifyOSC777(title, body);
		}
	});
}
