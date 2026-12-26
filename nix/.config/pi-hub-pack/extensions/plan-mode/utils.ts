/**
 * Pure utility functions for Plan Mode.
 */

const SAFE_ENV_BASENAMES = new Set([".env.example", ".env.sample", ".env.template"]);

const CREDENTIAL_FILE_REF_PATTERN =
	/(?:^|[\s"'=:/\\({<])(mcp-auth\.json|auth\.json|\.credentials\.json|ai-assistant[\\/]env)(?=$|[\s"'`;|&><)}\],])/;
const DOT_ENV_REF_PATTERN = /(?:^|[\s"'=:/\\({<])(\.env(?:\.[A-Za-z0-9._-]+)?)(?=$|[\s"'`;|&><)}\],])/g;
const PROC_ENVIRON_PATTERN = /\/proc\/[^\s"'`;|&><)]+\/environ\b/;

const RAW_ENV_DUMP_PATTERNS = [
	// Raw `printenv` anywhere in a command or subshell
	/(?:^|[;&|(\n`])\s*(?:command\s+|exec\s+|builtin\s+|sudo\s+)?(?:\/[\w./-]*\/)?printenv\b/,
	// Raw `env` (bare or with flags/assignments only, no command) anywhere in a command or subshell
	/(?:^|[;&|(\n`])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:command\s+|exec\s+|sudo\s+)?(?:\/[\w./-]*\/)?env(?:\s+(?:-[A-Za-z0-9=-]+|[A-Za-z_][A-Za-z0-9_]*=\S*))*\s*(?:$|[;&|)\n`])/,
	// Bare `set` (no args/options) dumping shell & environment variables
	/(?:^|[;&|(\n`])\s*(?:command\s+|builtin\s+)?set(?:\s*$|\s*[;&|)\n`])/,
	// Bare `export` or `export -p` dumping exported variables
	/(?:^|[;&|(\n`])\s*(?:command\s+|builtin\s+)?export(?:\s+-p)?(?:\s*$|\s*[;&|)\n`])/,
];

const DESTRUCTIVE_PATTERNS = [
	/\brm\b/i,
	/\brmdir\b/i,
	/\bmv\b/i,
	/\bcp\b/i,
	/\bmkdir\b/i,
	/\btouch\b/i,
	/\bchmod\b/i,
	/\bchown\b/i,
	/\bchgrp\b/i,
	/\bln\b/i,
	/\btee\b/i,
	/\btruncate\b/i,
	/\bdd\b/i,
	/\bmkfs(\.\w+)?\b/i,
	/\bshred\b/i,
	/(^|[^<])>(?!>)/,
	/>>/,
	/<>/,
	/>\|/,
	// Pipes into shells or command evaluators (e.g. `curl ... | bash`, `cat script | sh`)
	/\|\s*(?:env\s+|command\s+|exec\s+|sudo\s+)?(?:\/[\w./-]*\/)?(?:ba|z|da|a|k)?sh\b/i,
	/\|\s*(?:env\s+|command\s+|exec\s+|sudo\s+)?(?:\/[\w./-]*\/)?(?:fish|eval|source)\b/i,
	// In-place sed edits
	/\bsed\b[^\n;|&]*\s-i\b/i,
	// Mutating curl / file-writing wget invocations
	/\bcurl\b[^\n;|&]*(?:\s-[oOdFT]\b|\s--(?:output|remote-name|data(?:-[a-z]+)?|form|upload-file)\b|\s(?:-X|--request)\s*(?:POST|PUT|DELETE|PATCH)\b)/i,
	/\bwget\b[^\n;|&]*(?:\s-O\s*(?!-\s*(?:$|[|;&\n]))|\s--output-document=(?!-\s*(?:$|[|;&\n])))/i,
	/\bnpm\s+(install|uninstall|update|ci|link|publish)/i,
	/\byarn\s+(add|remove|install|publish)/i,
	/\bpnpm\s+(add|remove|install|publish)/i,
	/\bpip\s+(install|uninstall)/i,
	/\bapt(-get)?\s+(install|remove|purge|update|upgrade)/i,
	/\bbrew\s+(install|uninstall|upgrade)/i,
	/\bgit\s+(add|commit|push|pull|merge|rebase|reset|checkout|clean|restore|switch|am|apply|branch\s+-[dD]|stash|cherry-pick|revert|tag|init|clone)/i,
	/\bsudo\b/i,
	/\bsu\b/i,
	/\bkill\b/i,
	/\bpkill\b/i,
	/\bkillall\b/i,
	/\breboot\b/i,
	/\bshutdown\b/i,
	/\bsystemctl\s+(start|stop|restart|enable|disable)/i,
	/\bservice\s+\S+\s+(start|stop|restart)/i,
	/\b(vim?|nano|emacs|code|subl)\b/i,
];

const SAFE_PATTERNS = [
	/^\s*cat\b/,
	/^\s*head\b/,
	/^\s*tail\b/,
	/^\s*less\b/,
	/^\s*more\b/,
	/^\s*grep\b/,
	/^\s*find\b/,
	/^\s*ls\b/,
	/^\s*pwd\b/,
	/^\s*echo\b/,
	/^\s*printf\b/,
	/^\s*wc\b/,
	/^\s*sort\b/,
	/^\s*uniq\b/,
	/^\s*diff\b/,
	/^\s*file\b/,
	/^\s*stat\b/,
	/^\s*du\b/,
	/^\s*df\b/,
	/^\s*tree\b/,
	/^\s*which\b/,
	/^\s*whereis\b/,
	/^\s*type\b/,
	/^\s*uname\b/,
	/^\s*whoami\b/,
	/^\s*id\b/,
	/^\s*date\b/,
	/^\s*cal\b/,
	/^\s*uptime\b/,
	/^\s*ps\b/,
	/^\s*free\b/,
	/^\s*git\s+(status|log|diff|show|branch|remote|config\s+--get)/i,
	/^\s*git\s+ls-/i,
	/^\s*codegraph\b/i,
	/^\s*rtk\b/i,
	/^\s*pi\s+(list|mcp\s+list|--list-models)\b/i,
	/^\s*uv\s+run\s+(pytest|ai-evals|qwen4\s+eval)\b/i,
	/^\s*nix\s+(eval|flake\s+check|fmt\s+--\s+--check)\b/i,
	/^\s*npm\s+(list|ls|view|info|search|outdated|audit)/i,
	/^\s*yarn\s+(list|info|why|audit)/i,
	/^\s*node\s+--version/i,
	/^\s*python3?\s+--version/i,
	/^\s*curl\s/i,
	/^\s*wget\s+-O\s*-/i,
	/^\s*jq\b/,
	/^\s*sed\s+-n/i,
	/^\s*awk\b/,
	/^\s*rg\b/,
	/^\s*fd\b/,
	/^\s*bat\b/,
	/^\s*eza\b/,
];

export function referencesSecretFile(command: string): boolean {
	if (CREDENTIAL_FILE_REF_PATTERN.test(command)) return true;
	if (PROC_ENVIRON_PATTERN.test(command)) return true;
	for (const match of command.matchAll(DOT_ENV_REF_PATTERN)) {
		if (!SAFE_ENV_BASENAMES.has(match[1])) {
			return true;
		}
	}
	return false;
}

export function isRawEnvDumpCommand(command: string): boolean {
	return RAW_ENV_DUMP_PATTERNS.some((p) => p.test(command));
}

export function isSafeCommand(command: string): boolean {
	if (!command || !command.trim()) return false;
	if (referencesSecretFile(command)) return false;
	if (isRawEnvDumpCommand(command)) return false;
	const isDestructive = DESTRUCTIVE_PATTERNS.some((p) => p.test(command));
	const isSafe = SAFE_PATTERNS.some((p) => p.test(command));
	return !isDestructive && isSafe;
}

export interface TodoItem {
	step: number;
	text: string;
	completed: boolean;
}

export interface PlanCompactionState {
	planModeEnabled: boolean;
	executionMode: boolean;
	todoItems: TodoItem[];
}

const PLAN_STATE_START_MARKER = "<!-- plan-mode-state:start -->";
const PLAN_STATE_END_MARKER = "<!-- plan-mode-state:end -->";

export function formatPlanCompactionBlock(state: PlanCompactionState): string {
	const modeLabel = state.executionMode
		? "executing"
		: state.planModeEnabled
			? "plan (read-only)"
			: "idle";
	const completed = state.todoItems.filter((t) => t.completed).length;
	const total = state.todoItems.length;
	const lines: string[] = [
		PLAN_STATE_START_MARKER,
		"## Active Plan State",
		`- Mode: ${modeLabel}`,
	];

	if (total > 0) {
		lines.push(`- Progress: ${completed}/${total} steps completed`);
		lines.push("### Plan Todos");
		for (const item of state.todoItems) {
			lines.push(`- [${item.completed ? "x" : " "}] Step ${item.step}: ${item.text}`);
		}
	}

	lines.push("### Active Constraints & Repo Invariants");
	if (state.planModeEnabled) {
		lines.push("- Plan mode is ACTIVE: stay read-only (`edit`/`write` disabled; bash allowlisted only).");
	}
	if (state.executionMode && total > 0) {
		lines.push("- Execute remaining unchecked steps in order and emit `[DONE:n]` after completing each step.");
	}
	lines.push(
		"- Preserve repo invariants from AGENTS.md/GEMINI.md/CLAUDE.md (including Gentoo host-Python `uv` flags, stdlib-only base modules, no secrets/auth.json reads, and no `git push`).",
	);
	lines.push(PLAN_STATE_END_MARKER);
	return lines.join("\n");
}

export function buildPlanCompactionInstructions(
	baseInstructions: string | undefined,
	state: PlanCompactionState,
): string {
	const planBlock = formatPlanCompactionBlock(state);
	const focus = [
		"Preserve the active plan mode state, exact numbered todo steps with completion status, remaining work, and all repository invariants/red lines verbatim in the summary:",
		planBlock,
	].join("\n\n");
	const trimmedBase = baseInstructions?.trim();
	return trimmedBase ? `${trimmedBase}\n\n${focus}` : focus;
}

export function appendPlanStateToSummary(summary: string, planBlock: string): string {
	const markerPattern = new RegExp(
		`${PLAN_STATE_START_MARKER}[\\s\\S]*?${PLAN_STATE_END_MARKER}`,
		"g",
	);
	const cleaned = summary.replace(markerPattern, "").trimEnd();
	const fileTagMatch = cleaned.match(/\n<(?:read|modified)-files>/);
	if (fileTagMatch && fileTagMatch.index !== undefined) {
		const before = cleaned.slice(0, fileTagMatch.index).trimEnd();
		const after = cleaned.slice(fileTagMatch.index).trimStart();
		return `${before}\n\n${planBlock}\n\n${after}`;
	}
	return cleaned ? `${cleaned}\n\n${planBlock}` : planBlock;
}

export function cleanStepText(text: string): string {
	let cleaned = text
		.replace(/\*{1,2}([^*]+)\*{1,2}/g, "$1")
		.replace(/`([^`]+)`/g, "$1")
		.replace(
			/^(Use|Run|Execute|Create|Write|Read|Check|Verify|Update|Modify|Add|Remove|Delete|Install)\s+(the\s+)?/i,
			"",
		)
		.replace(/\s+/g, " ")
		.trim();

	if (cleaned.length > 0) {
		cleaned = cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
	}
	return cleaned;
}

export function extractTodoItems(message: string): TodoItem[] {
	const items: TodoItem[] = [];
	const headers = [...message.matchAll(/\*{0,2}Plan:\*{0,2}\s*\n/gi)];
	if (headers.length === 0) return items;
	const lastHeader = headers[headers.length - 1];
	const planSection = message.slice((lastHeader.index ?? 0) + lastHeader[0].length);
	const numberedPattern = /^\s*(\d+)[.)]\s+(.+)$/gm;

	for (const match of planSection.matchAll(numberedPattern)) {
		const text = match[2]
			.trim()
			.replace(/\*{1,2}$/, "")
			.trim();
		if (text.length > 5 && !text.startsWith("/") && !text.startsWith("-")) {
			const cleaned = cleanStepText(text);
			if (cleaned.length > 3) {
				items.push({ step: items.length + 1, text: cleaned, completed: false });
			}
		}
	}
	return items;
}

export function extractDoneSteps(message: string): number[] {
	const steps: number[] = [];
	for (const match of message.matchAll(/\[DONE\s*:?\s*(\d+)\]/gi)) {
		steps.push(Number(match[1]));
	}
	for (const match of message.matchAll(/\bDone\s*:\s*(\d+)\b/gi)) {
		steps.push(Number(match[1]));
	}
	for (const match of message.matchAll(/\bStep\s*(\d+)\s+(?:is\s+)?(?:done|complete|completed|finished)\b/gi)) {
		steps.push(Number(match[1]));
	}
	return [...new Set(steps)];
}

export function markCompletedSteps(text: string, items: TodoItem[]): number {
	const doneSteps = extractDoneSteps(text);
	let marked = 0;
	for (const step of doneSteps) {
		const item = items.find((t) => t.step === step && !t.completed);
		if (item) {
			item.completed = true;
			marked++;
		}
	}
	return marked;
}

export function allStepsComplete(message: string): boolean {
	return (
		/(?:all|every)\s+steps?\s+(?:(?:are|is)\s+)?(?:done|complete|completed|finished)/i.test(message) ||
		/\b(?:the\s+)?plan\s+(?:is\s+)?(?:complete|completed|done)\b/i.test(message)
	);
}
