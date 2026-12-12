/**
 * Workspace Trust Extension
 *
 * Automatically trusts known personal workspace and ai-task Git worktree roots
 * so headless runs (--mode json, --print) and fresh Herdr worktree tasks do not
 * block on interactive trust dialogs or silently skip project .pi / .agents/skills.
 *
 * Directories outside the configured roots return "undecided" so Pi's normal
 * project-trust flow applies.
 */

import { existsSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve, sep } from "node:path";
import type { ExtensionAPI, ProjectTrustEventResult } from "@earendil-works/pi-coding-agent";

function canonicalize(rawPath: string): string {
	const resolved = resolve(rawPath);
	try {
		return realpathSync(resolved);
	} catch {
		return resolved;
	}
}

function getTrustedRoots(): string[] {
	const home = homedir();
	const candidates = [
		process.env.AI_WORKSPACE_ROOT?.trim() || "",
		process.env.AI_TASK_WORKTREE_ROOT?.trim() || "",
		join(home, "workspace"),
		join(home, ".local", "share", "ai-task", "worktrees"),
		join(home, ".config", "pi-hub-pack"),
	].filter((item) => item.length > 0);

	const roots = new Set<string>();
	for (const cand of candidates) {
		const normalized = existsSync(cand) ? canonicalize(cand) : resolve(cand);
		roots.add(normalized);
	}
	return [...roots];
}

function isInsideRoot(target: string, root: string): boolean {
	if (target === root) return true;
	const prefix = root.endsWith(sep) ? root : `${root}${sep}`;
	return target.startsWith(prefix);
}

export default function workspaceTrustExtension(pi: ExtensionAPI): void {
	pi.on("project_trust", async (event): Promise<ProjectTrustEventResult> => {
		const target = canonicalize(event.cwd);
		const trustedRoots = getTrustedRoots();
		for (const root of trustedRoots) {
			if (isInsideRoot(target, root)) {
				return { trusted: "yes" };
			}
		}
		return { trusted: "undecided" };
	});
}
