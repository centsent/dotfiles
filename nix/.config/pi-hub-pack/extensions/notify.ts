/**
 * Terminal Notify Extension (TUI-Safe)
 *
 * Emits native terminal notifications (OSC 777 for Ghostty/iTerm2/WezTerm,
 * OSC 99 for Kitty) when an interactive Pi run settles. Strictly skipped in
 * non-TUI / piped / JSON / RPC modes so stdout streams stay completely clean.
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

function notifyOSC777(title: string, body: string): void {
	process.stdout.write(`\x1b]777;notify;${title};${body}\x07`);
}

function notifyOSC99(title: string, body: string): void {
	process.stdout.write(`\x1b]99;i=1:d=0;${title}\x1b\\`);
	process.stdout.write(`\x1b]99;i=1:p=body;${body}\x1b\\`);
}

export default function notifyExtension(pi: ExtensionAPI): void {
	pi.on("agent_settled", async (event, ctx) => {
		if (!ctx.hasUI || ctx.mode !== "tui" || !process.stdout.isTTY || event.aborted) {
			return;
		}
		if (process.env.KITTY_WINDOW_ID) {
			notifyOSC99("Pi", "Ready for input");
		} else {
			notifyOSC777("Pi", "Ready for input");
		}
	});
}
