/**
 * Git Checkpoint Extension
 *
 * Captures lightweight working-tree checkpoints at `turn_start` inside git
 * worktrees without mutating the working tree or `refs/stash`:
 * - Uses `ai-task checkpoint` / `ai-task rewind` when running inside an
 *   `ai-task` shadow-index worktree context.
 * - Otherwise uses `git stash create` (for dirty tracked changes) or records
 *   the clean `HEAD` commit so edits during the turn can still be rewound.
 *
 * Associates checkpoint refs with Pi session entry IDs:
 * - On `session_before_fork`, offers to restore code state in TUI mode.
 * - Registers `/checkpoint [list|restore|create]` for manual inspection/restore.
 */

import { existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

export type CheckpointKind = "ai-task" | "git-stash" | "git-head";

export interface CheckpointRecord {
	id: string;
	kind: CheckpointKind;
	ref: string;
	headSha: string;
	entryId?: string;
	turnIndex: number;
	timestamp: string;
	label: string;
	cwd: string;
	aiTask?: { repo: string; taskId: string };
}

interface AiTaskContext {
	repo: string;
	taskId: string;
	shadowDir: string;
}

const MAX_CHECKPOINTS = 50;

function sanitizeRepoName(name: string): string {
	const cleaned = name.trim().replace(/[^A-Za-z0-9._-]+/g, "-");
	return cleaned || "repo";
}

export function detectAiTaskContext(
	repoRoot: string,
	branch: string,
	env: NodeJS.ProcessEnv = process.env,
): AiTaskContext | undefined {
	const candidateRoots = [
		env.AI_TASK_SANDBOX_HOME_ROOT?.trim(),
		"/tmp/ai-homes",
		join(tmpdir(), "ai-homes"),
	].filter((v): v is string => Boolean(v));

	const envRepo = env.AI_TASK_REPO?.trim();
	const envTaskId = env.AI_TASK_ID?.trim();
	if (envRepo && envTaskId) {
		const safeRepo = sanitizeRepoName(envRepo);
		for (const root of candidateRoots) {
			const shadowDir = join(root, `${safeRepo}-${envTaskId}`, "shadow.git");
			if (existsSync(join(shadowDir, "HEAD"))) {
				return { repo: envRepo, taskId: envTaskId, shadowDir };
			}
		}
	}

	if (!branch.startsWith("ai/")) return undefined;
	const taskId = branch.slice(3).trim();
	if (!taskId) return undefined;

	const wtName = basename(repoRoot);
	const suffix = `-${taskId}`;
	if (!wtName.endsWith(suffix) || wtName.length <= suffix.length) return undefined;

	const repoName = wtName.slice(0, -suffix.length);
	const safeRepo = sanitizeRepoName(repoName);
	for (const root of candidateRoots) {
		const shadowDir = join(root, `${safeRepo}-${taskId}`, "shadow.git");
		if (existsSync(join(shadowDir, "HEAD"))) {
			return { repo: repoName, taskId, shadowDir };
		}
	}
	return undefined;
}

export default function gitCheckpointExtension(pi: ExtensionAPI): void {
	const checkpoints: CheckpointRecord[] = [];
	const byEntryId = new Map<string, CheckpointRecord>();
	let nextSeq = 1;
	let currentEntryId: string | undefined;

	function resetStore(): void {
		checkpoints.length = 0;
		byEntryId.clear();
		nextSeq = 1;
		currentEntryId = undefined;
	}

	function recordCheckpoint(cp: CheckpointRecord): CheckpointRecord {
		// Avoid duplicating identical consecutive snapshot for the same entryId/ref.
		const last = checkpoints[checkpoints.length - 1];
		if (last && last.kind === cp.kind && last.ref === cp.ref && last.headSha === cp.headSha) {
			if (cp.entryId) {
				byEntryId.set(cp.entryId, last);
			}
			return last;
		}
		checkpoints.push(cp);
		if (cp.entryId) {
			byEntryId.set(cp.entryId, cp);
		}
		while (checkpoints.length > MAX_CHECKPOINTS) {
			const removed = checkpoints.shift();
			if (removed?.entryId && byEntryId.get(removed.entryId) === removed) {
				byEntryId.delete(removed.entryId);
			}
		}
		return cp;
	}

	async function inspectGitWorktree(
		cwd: string,
	): Promise<{ repoRoot: string; branch: string; headSha: string } | undefined> {
		const inside = await pi.exec("git", ["rev-parse", "--is-inside-work-tree"], { cwd, timeout: 4000 });
		if (inside.code !== 0 || inside.stdout.trim() !== "true") {
			return undefined;
		}
		const rev = await pi.exec("git", ["rev-parse", "--show-toplevel", "HEAD"], { cwd, timeout: 4000 });
		if (rev.code !== 0) return undefined;
		const lines = rev.stdout
			.split("\n")
			.map((l) => l.trim())
			.filter(Boolean);
		if (lines.length < 2) return undefined;
		const [repoRoot, headSha] = lines;
		const branchRes = await pi.exec("git", ["rev-parse", "--abbrev-ref", "HEAD"], { cwd, timeout: 4000 });
		const branch = branchRes.code === 0 ? branchRes.stdout.trim() : "";
		return { repoRoot, branch, headSha };
	}

	async function captureCheckpoint(
		ctx: ExtensionContext,
		turnIndex: number,
		label: string,
		entryId?: string,
	): Promise<CheckpointRecord | undefined> {
		const info = await inspectGitWorktree(ctx.cwd);
		if (!info) return undefined;

		const timestamp = new Date().toISOString();
		const aiTaskCtx = detectAiTaskContext(info.repoRoot, info.branch);
		if (aiTaskCtx) {
			try {
				const cpRes = await pi.exec(
					"ai-task",
					["checkpoint", aiTaskCtx.repo, aiTaskCtx.taskId, "--label", label, "--json"],
					{ cwd: info.repoRoot, timeout: 10_000 },
				);
				if (cpRes.code === 0 && cpRes.stdout.trim()) {
					const parsed = JSON.parse(cpRes.stdout) as { ok?: boolean; checkpoint?: { id?: string; tree?: string } };
					const ref = parsed?.checkpoint?.id || parsed?.checkpoint?.tree;
					if (parsed?.ok && ref) {
						return recordCheckpoint({
							id: `cp-${nextSeq++}`,
							kind: "ai-task",
							ref,
							headSha: info.headSha,
							entryId,
							turnIndex,
							timestamp,
							label,
							cwd: info.repoRoot,
							aiTask: { repo: aiTaskCtx.repo, taskId: aiTaskCtx.taskId },
						});
					}
				}
			} catch {
				// Fall through to lightweight git stash create.
			}
		}

		// Lightweight `git stash create`: creates a dangling commit for dirty tracked changes
		// without modifying the working tree, index, or refs/stash stack.
		const stashRes = await pi.exec("git", ["stash", "create"], { cwd: info.repoRoot, timeout: 6000 });
		const stashRef = stashRes.code === 0 ? stashRes.stdout.trim() : "";
		if (stashRef) {
			return recordCheckpoint({
				id: `cp-${nextSeq++}`,
				kind: "git-stash",
				ref: stashRef,
				headSha: info.headSha,
				entryId,
				turnIndex,
				timestamp,
				label,
				cwd: info.repoRoot,
			});
		}

		// Clean working tree before edits: record HEAD so post-edit rewind can restore clean state.
		return recordCheckpoint({
			id: `cp-${nextSeq++}`,
			kind: "git-head",
			ref: info.headSha,
			headSha: info.headSha,
			entryId,
			turnIndex,
			timestamp,
			label,
			cwd: info.repoRoot,
		});
	}

	async function restoreCheckpoint(
		cp: CheckpointRecord,
	): Promise<{ ok: boolean; safetyRef?: string; message: string }> {
		if (cp.kind === "ai-task" && cp.aiTask) {
			const res = await pi.exec("ai-task", ["rewind", cp.aiTask.repo, cp.aiTask.taskId, cp.ref, "--json"], {
				cwd: cp.cwd,
				timeout: 15_000,
			});
			if (res.code === 0) {
				return { ok: true, message: `Restored ai-task checkpoint ${cp.id} (${cp.ref})` };
			}
			return {
				ok: false,
				message: `ai-task rewind failed: ${(res.stderr || res.stdout).trim() || `exit ${res.code}`}`,
			};
		}

		// Capture a non-destructive safety snapshot of current tracked changes before restoring.
		const safetyRes = await pi.exec("git", ["stash", "create"], { cwd: cp.cwd, timeout: 6000 });
		const safetyRef = safetyRes.code === 0 ? safetyRes.stdout.trim() || undefined : undefined;

		// Restore tracked worktree files without staging unstaged edits; fall back to `git checkout`
		// only if `git restore` is unavailable on older Git.
		let restoreRes = await pi.exec(
			"git",
			["restore", "--source", cp.ref, "--worktree", "--", "."],
			{ cwd: cp.cwd, timeout: 10_000 },
		);
		let usedCheckoutFallback = false;
		if (restoreRes.code !== 0) {
			restoreRes = await pi.exec("git", ["checkout", cp.ref, "--", "."], { cwd: cp.cwd, timeout: 10_000 });
			usedCheckoutFallback = true;
		}
		if (restoreRes.code !== 0) {
			return {
				ok: false,
				safetyRef,
				message: `git restore failed: ${(restoreRes.stderr || restoreRes.stdout).trim() || `exit ${restoreRes.code}`}`,
			};
		}

		// Preserve original index state at checkpoint time (parent 2 for git-stash, HEAD commit for git-head).
		const indexTreeRef = cp.kind === "git-stash" ? `${cp.ref}^2` : cp.ref;
		const idxRes = await pi.exec("git", ["read-tree", indexTreeRef], { cwd: cp.cwd, timeout: 6000 });
		if (idxRes.code !== 0 && usedCheckoutFallback && cp.kind === "git-stash") {
			// Best-effort unstage if synthetic stash ref lacked ^2 after checkout fallback.
			await pi.exec("git", ["read-tree", cp.headSha], { cwd: cp.cwd, timeout: 6000 });
		}

		const shortRef = cp.ref.slice(0, 10);
		const suffix = safetyRef ? ` (pre-restore snapshot: ${safetyRef.slice(0, 10)})` : "";
		return {
			ok: true,
			safetyRef,
			message: `Restored ${cp.id} [${cp.kind} ${shortRef}]${suffix}`,
		};
	}

	function resolveTargetCheckpoint(query: string): CheckpointRecord | undefined {
		const needle = query.trim();
		if (!needle) return undefined;
		return (
			checkpoints.find((c) => c.id === needle) ??
			byEntryId.get(needle) ??
			checkpoints.find((c) => c.ref === needle || c.ref.startsWith(needle))
		);
	}

	function formatCheckpointLine(cp: CheckpointRecord): string {
		const shortRef = cp.kind === "ai-task" ? cp.ref : cp.ref.slice(0, 10);
		const entryTag = cp.entryId ? ` entry=${cp.entryId.slice(0, 8)}` : "";
		return `${cp.id}  [${cp.kind}]  ${shortRef}  (${cp.label}${entryTag})`;
	}

	pi.on("session_start", async (event) => {
		if (event.reason === "new" || event.reason === "resume") {
			resetStore();
		}
	});

	pi.on("message_end", async (_event, ctx) => {
		const leaf = ctx.sessionManager?.getLeafEntry?.();
		if (leaf?.id) currentEntryId = leaf.id;
	});

	pi.on("tool_result", async (_event, ctx) => {
		const leaf = ctx.sessionManager?.getLeafEntry?.();
		if (leaf?.id) currentEntryId = leaf.id;
	});

	pi.on("turn_start", async (event, ctx) => {
		const leaf = ctx.sessionManager?.getLeafEntry?.();
		const entryId = leaf?.id ?? currentEntryId;
		if (entryId) currentEntryId = entryId;
		try {
			await captureCheckpoint(ctx, event.turnIndex ?? 0, `turn-${event.turnIndex ?? 0}`, entryId);
		} catch {
			// Best-effort checkpointing: never block a turn on git/tool errors.
		}
	});

	pi.on("session_before_fork", async (event, ctx) => {
		const cp = byEntryId.get(event.entryId);
		if (!cp || !ctx.hasUI) return;

		const shortRef = cp.kind === "ai-task" ? cp.ref : cp.ref.slice(0, 10);
		const choice = await ctx.ui.select(`Restore code state to checkpoint ${cp.id} (${cp.kind} ${shortRef})?`, [
			"Yes, restore code to that point",
			"No, keep current code",
		]);
		if (choice?.startsWith("Yes")) {
			const res = await restoreCheckpoint(cp);
			ctx.ui.notify(res.message, res.ok ? "info" : "error");
		}
	});

	pi.registerCommand("checkpoint", {
		description: "Inspect, create, or restore git checkpoints: /checkpoint [list|restore <id>|create [label]]",
		handler: async (args, ctx) => {
			const tokens = args.trim().split(/\s+/).filter(Boolean);
			const sub = (tokens[0] ?? "list").toLowerCase();

			if (sub === "list") {
				if (checkpoints.length === 0) {
					ctx.ui.notify("No checkpoints recorded in this session yet.", "info");
					return;
				}
				const lines = [...checkpoints].reverse().map(formatCheckpointLine);
				ctx.ui.notify(`Checkpoints (newest first):\n${lines.join("\n")}`, "info");
				return;
			}

			if (sub === "create") {
				const label = tokens.slice(1).join(" ") || "manual";
				const leaf = ctx.sessionManager?.getLeafEntry?.();
				const cp = await captureCheckpoint(ctx, -1, label, leaf?.id ?? currentEntryId);
				if (!cp) {
					ctx.ui.notify("Not inside a git worktree; no checkpoint created.", "warning");
					return;
				}
				ctx.ui.notify(`Recorded checkpoint ${formatCheckpointLine(cp)}`, "info");
				return;
			}

			if (sub === "restore") {
				if (checkpoints.length === 0) {
					ctx.ui.notify("No checkpoints available to restore.", "warning");
					return;
				}
				const query = tokens[1];
				let target: CheckpointRecord | undefined;
				if (query) {
					target = resolveTargetCheckpoint(query);
					if (!target) {
						ctx.ui.notify(`Checkpoint "${query}" not found. Run /checkpoint list.`, "warning");
						return;
					}
				} else if (ctx.hasUI) {
					const ordered = [...checkpoints].reverse();
					const labels = ordered.map(formatCheckpointLine);
					const chosen = await ctx.ui.select("Select checkpoint to restore", labels);
					if (!chosen) return;
					const chosenIdx = labels.indexOf(chosen);
					target = chosenIdx >= 0 ? ordered[chosenIdx] : undefined;
				} else {
					ctx.ui.notify("Usage: /checkpoint restore <cp-id|entry-id|sha>", "warning");
					return;
				}
				if (!target) return;

				if (ctx.hasUI) {
					const ok = await ctx.ui.confirm(
						`Restore ${target.id}?`,
						`Tracked working-tree files in ${target.cwd} will be restored to ${target.kind} ${target.ref.slice(0, 12)}.`,
					);
					if (!ok) {
						ctx.ui.notify("Checkpoint restore cancelled.", "info");
						return;
					}
				}

				const res = await restoreCheckpoint(target);
				ctx.ui.notify(res.message, res.ok ? "info" : "error");
				return;
			}

			ctx.ui.notify("Usage: /checkpoint [list | restore [id] | create [label]]", "warning");
		},
	});
}
