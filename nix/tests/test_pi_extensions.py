"""Verify pi-hub-pack guardrails-rtk extension flag and secret-file protections."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

EXTENSION_PATH = (
    Path(__file__).resolve().parents[1]
    / ".config/pi-hub-pack/extensions/guardrails-rtk.ts"
)


class GuardrailsRtkExtensionTest(unittest.TestCase):
    def _run_js_harness(self, skip_flag: bool, env_override: dict[str, str] | None = None):
        runtime = shutil.which("node") or shutil.which("bun")
        if not runtime:
            self.skipTest("Neither node nor bun is available to execute guardrails-rtk.ts")

        script = """
import assert from "node:assert/strict";
import { homedir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const extPath = process.env.EXT_PATH;
const skipFlag = process.env.TEST_SKIP_FLAG === "1";

const { default: guardrails } = await import(pathToFileURL(extPath).href);

const flags = new Map();
const handlers = new Map();
const api = {
  registerFlag(name, options) {
    flags.set(name, options);
  },
  getFlag(name) {
    if (name === "dangerously-skip-permissions") return skipFlag;
    return flags.get(name)?.default;
  },
  on(event, fn) {
    const list = handlers.get(event) ?? [];
    list.push(fn);
    handlers.set(event, list);
  },
};

guardrails(api);

const flagDef = flags.get("dangerously-skip-permissions");
assert.ok(flagDef, "dangerously-skip-permissions flag must be registered");
assert.equal(flagDef.type, "boolean");
assert.equal(flagDef.default, false);

const statusUpdates = [];
let selectCalls = 0;
const makeCtx = (hasUI, mode) => ({
  cwd: "/tmp/demo-repo",
  hasUI,
  mode,
  ui: {
    theme: { fg: (_color, text) => text },
    setStatus(key, value) {
      statusUpdates.push([key, value ?? null]);
    },
    async select() {
      selectCalls += 1;
      return "Block";
    },
  },
});

for (const fn of handlers.get("session_start") ?? []) {
  await fn({}, makeCtx(true, "tui"));
}

const toolCall = handlers.get("tool_call")?.[0];
assert.ok(toolCall, "tool_call handler must be registered");

const callTool = (toolName, input, hasUI = true, mode = "tui") =>
  toolCall({ toolName, input: { ...input } }, makeCtx(hasUI, mode));

const home = homedir();
const results = {
  statusUpdates,
  gitPushTui: (await callTool("bash", { command: "git push origin main" }, true, "tui")) ?? null,
  gitPushHeadless: (await callTool("bash", { command: "git push origin main" }, false, "print")) ?? null,
  rmRfTui: (await callTool("bash", { command: "rm -rf /tmp/scratch" }, true, "tui")) ?? null,
  sudoTui: (await callTool("bash", { command: "sudo ls" }, true, "tui")) ?? null,
  chmod777Tui: (await callTool("bash", { command: "chmod 777 /tmp/foo" }, true, "tui")) ?? null,
  noVerify: (await callTool("bash", { command: "git commit --no-verify -m x" }, true, "tui")) ?? null,
  readAuth: (await callTool("read", { path: join(home, ".pi/agent/auth.json") }, true, "tui")) ?? null,
  readMcpAuth: (await callTool("read", { path: join(home, ".pi/agent/mcp-auth.json") }, true, "tui")) ?? null,
  readAiEnv: (await callTool("read", { path: join(home, ".config/ai-assistant/env") }, true, "tui")) ?? null,
  writeDotEnv: (await callTool("write", { path: ".env" }, true, "tui")) ?? null,
  writeDotEnvExample: (await callTool("write", { path: ".env.example" }, true, "tui")) ?? null,
  editGitConfig: (await callTool("edit", { path: ".git/config" }, true, "tui")) ?? null,
  selectCalls,
};
console.log(JSON.stringify(results));
"""
        env = {
            **os.environ,
            "EXT_PATH": str(EXTENSION_PATH),
            "TEST_SKIP_FLAG": "1" if skip_flag else "0",
            "PI_DISABLE_RTK": "1",
        }
        env.pop("PI_DANGEROUSLY_SKIP_PERMISSIONS", None)
        if env_override:
            env.update(env_override)

        cmd = [runtime, "--input-type=module", "-e", script] if Path(runtime).name == "node" else [runtime, "-e", script]
        proc = subprocess.run(cmd, env=env, text=True, capture_output=True, check=True)
        return json.loads(proc.stdout)

    def test_default_mode_prompts_high_risk_and_blocks_secrets(self):
        data = self._run_js_harness(skip_flag=False)
        self.assertEqual(data["statusUpdates"], [["guardrails", None]])
        self.assertEqual(data["selectCalls"], 4)
        for key in ("gitPushTui", "gitPushHeadless", "rmRfTui", "sudoTui", "chmod777Tui"):
            self.assertTrue(data[key]["block"], f"expected {key} to block in default mode")
        for key in ("noVerify", "readAuth", "readMcpAuth", "readAiEnv", "writeDotEnv", "editGitConfig"):
            self.assertTrue(data[key]["block"], f"expected {key} to be blocked")
        self.assertIsNone(data["writeDotEnvExample"])

    def test_skip_permissions_allows_high_risk_including_git_push_but_keeps_secret_guardrails(self):
        for label, skip_flag, env_override in (
            ("cli_flag", True, None),
            ("env_var", False, {"PI_DANGEROUSLY_SKIP_PERMISSIONS": "1"}),
        ):
            with self.subTest(mode=label):
                data = self._run_js_harness(skip_flag=skip_flag, env_override=env_override)
                self.assertEqual(data["statusUpdates"], [["guardrails", "skip-perms"]])
                self.assertEqual(data["selectCalls"], 0)
                for key in ("gitPushTui", "gitPushHeadless", "rmRfTui", "sudoTui", "chmod777Tui"):
                    self.assertIsNone(data[key], f"expected {key} to be allowed in {label} mode")
                for key in ("noVerify", "readAuth", "readMcpAuth", "readAiEnv", "writeDotEnv", "editGitConfig"):
                    self.assertTrue(data[key]["block"], f"expected {key} to stay blocked in {label} mode")
                self.assertIsNone(data["writeDotEnvExample"])

    def test_pi_cli_help_lists_dangerously_skip_permissions_flag(self):
        pi_bin = shutil.which("pi")
        if not pi_bin:
            self.skipTest("pi binary is not installed")
        out = subprocess.check_output(
            [pi_bin, "--no-extensions", "-e", str(EXTENSION_PATH), "--help"],
            text=True,
        )
        self.assertIn("--dangerously-skip-permissions", out)


if __name__ == "__main__":
    unittest.main()
