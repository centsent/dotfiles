"""Regression tests for AI sandbox isolation and dotfiles -> ai-hub wiring."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
CORE_DIR = Path(__file__).resolve().parents[1] / "modules" / "core"
SANDBOX_SCRIPT = CORE_DIR / "ai-sandbox.sh"
AI_WORKFLOW_NIX = CORE_DIR / "ai-workflow.nix"
LOCAL_LLM_NIX = CORE_DIR / "local-llm.nix"
RESTART_SCRIPT = CORE_DIR / "ai-assistant-restart.sh"


class AiSandboxTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ai-sandbox-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.fake_home = self.base / "host-home"
        (self.fake_home / ".ssh").mkdir(parents=True)
        (self.fake_home / ".ssh" / "id_ed25519").write_text("PRIVATE-KEY-DO-NOT-LEAK\n")
        (self.fake_home / ".aws").mkdir(parents=True)
        (self.fake_home / ".aws" / "credentials").write_text("aws_secret=DO-NOT-LEAK\n")

        self.main_repo = self.base / "main-repo"
        self.main_repo.mkdir()
        self.worktree = self.base / "wt-task-001"
        self.sandbox_home_root = self.base / "sandbox-homes"

        self.git_env = {
            **os.environ,
            "HOME": str(self.fake_home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        subprocess.run(["git", "-C", str(self.main_repo), "init", "-q"], env=self.git_env, check=True)
        (self.main_repo / "README.md").write_text("initial\n")
        (self.main_repo / ".env").write_text("PROD_SECRET=TOP_SECRET_VALUE\n")
        subprocess.run(["git", "-C", str(self.main_repo), "add", "README.md"], env=self.git_env, check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.main_repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "Initial commit",
            ],
            env=self.git_env,
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.main_repo),
                "worktree",
                "add",
                "-qb",
                "ai/task-001",
                str(self.worktree),
            ],
            env=self.git_env,
            check=True,
        )

    def _sandbox_env(self) -> dict[str, str]:
        return {
            **os.environ,
            "HOME": str(self.fake_home),
            "AI_SANDBOX_HOME_ROOT": str(self.sandbox_home_root),
            "SECRET_LEAK_TEST": "SHOULD_NOT_PASS_THROUGH",
            "MAGPIE_GATEWAY_KEY": "LEGACY_KEY_SHOULD_NOT_PASS",
            "MAGPIE_GATEWAY_URL": "http://127.0.0.1:3425",
            "SSH_AUTH_SOCK": "/tmp/fake-ssh-agent.sock",
            "HC_TERMINAL_ID": "t99",
            "TERM_PROGRAM": "herdr",
        }

    def test_rejects_missing_arguments(self):
        result = subprocess.run(
            ["bash", str(SANDBOX_SCRIPT)],
            env=self._sandbox_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Usage:", result.stderr)

    def test_rejects_running_directly_in_main_repo(self):
        result = subprocess.run(
            ["bash", str(SANDBOX_SCRIPT), str(self.main_repo), str(self.main_repo), "true"],
            env=self._sandbox_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to run inside MAIN_REPO", result.stderr)

    def test_rejects_worktree_nested_inside_main_repo(self):
        nested = self.main_repo / "nested-wt"
        nested.mkdir()
        result = subprocess.run(
            ["bash", str(SANDBOX_SCRIPT), str(self.main_repo), str(nested), "true"],
            env=self._sandbox_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must live outside MAIN_REPO", result.stderr)

    @unittest.skipUnless(
        shutil.which("bwrap") or Path("/usr/bin/bwrap").exists(),
        "bubblewrap (bwrap) is required for live sandbox isolation tests",
    )
    def test_bwrap_isolates_credentials_and_allows_worktree_commit(self):
        probe_script = (
            "set -euo pipefail\n"
            f'test ! -e "$HOME/.ssh"\n'
            f'test ! -e "$HOME/.aws"\n'
            f'test ! -e "{self.main_repo}/.env"\n'
            'test -z "${SECRET_LEAK_TEST:-}"\n'
            'test -z "${MAGPIE_GATEWAY_KEY:-}"\n'
            'test -z "${MAGPIE_GATEWAY_URL:-}"\n'
            'test -z "${ANTHROPIC_BASE_URL:-}"\n'
            'test -z "${GOOGLE_GEMINI_BASE_URL:-}"\n'
            'test -z "${OPENAI_BASE_URL:-}"\n'
            'test -z "${SSH_AUTH_SOCK:-}"\n'
            'test "${HC_TERMINAL_ID:-}" = "t99"\n'
            'test "${TERM_PROGRAM:-}" = "herdr"\n'
            'test -f "$HOME/.claude/settings.json"\n'
            'grep -q "mcp__codegraph__codegraph_explore" "$HOME/.claude/settings.json"\n'
            'grep -q "gemini-2.5-pro" "$HOME/.gemini/settings.json"\n'
            'git status --short\n'
            'echo "sandbox change" > sandbox_note.txt\n'
            'git add sandbox_note.txt\n'
            'git commit -qm "test: commit inside sandbox"\n'
            'git rev-parse --abbrev-ref HEAD\n'
        )
        result = subprocess.run(
            [
                "bash",
                str(SANDBOX_SCRIPT),
                str(self.main_repo),
                str(self.worktree),
                "bash",
                "-c",
                probe_script,
            ],
            env=self._sandbox_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "ai/task-001")
        # Main repo working tree must remain untouched by the worktree commit.
        self.assertFalse((self.main_repo / "sandbox_note.txt").exists())
        main_log = subprocess.check_output(
            ["git", "-C", str(self.main_repo), "log", "--oneline", "ai/task-001", "-n", "1"],
            env=self.git_env,
            text=True,
        )
        self.assertIn("test: commit inside sandbox", main_log)


class AiAssistantRestartTest(unittest.TestCase):
    """ai-assistant-restart reloads the running hub after a sync without breaking it.

    The venv holds ai_hub as an editable install, so synced code is on disk at once but
    the running service keeps the routes it imported at startup until it restarts.
    """

    TOKEN = "hub-test-token"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ai-restart-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.venv = self.tmp / "venv"
        (self.venv / "bin").mkdir(parents=True)
        self.home = self.tmp / "home"
        (self.home / ".config" / "ai-assistant").mkdir(parents=True)
        (self.home / ".config" / "ai-assistant" / "env").write_text(
            f"AI_HUB_WEB_TOKEN='{self.TOKEN}'\nAI_HUB_WEB_PORT=8425\n", encoding="utf-8"
        )
        self.log = self.tmp / "calls.log"
        self.curl_stdin = self.tmp / "curl-stdin"
        self._stub(
            self.bin / "systemctl",
            'echo "systemctl $*" >> "$STUB_LOG"\n'
            'if [ "$2" = "is-active" ]; then [ "${STUB_ACTIVE:-1}" = 1 ]; exit $?; fi\n'
            "exit 0\n",
        )
        self._stub(
            self.bin / "curl",
            'echo "curl $*" >> "$STUB_LOG"\n'
            'cat > "$STUB_CURL_STDIN"\n'
            'if [ "${STUB_CURL_FAIL:-0}" = 1 ]; then exit 7; fi\n'
            "printf '{\"active_runs\": %s}\\n' \"${STUB_RUNS:-0}\"\n",
        )
        self._stub(
            self.venv / "bin" / "python",
            'case "$*" in *"import ai_hub"*) echo "python import-check" >> "$STUB_LOG"; '
            'exit "${STUB_IMPORT_EXIT:-0}";; esac\n'
            f'exec "{sys.executable}" "$@"\n',
        )

    @staticmethod
    def _stub(path: Path, body: str) -> None:
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def _run(self, path_dirs: list[Path] | None = None, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        dirs = path_dirs if path_dirs is not None else [self.bin, Path("/usr/bin"), Path("/bin")]
        full_env = {
            "PATH": os.pathsep.join(str(d) for d in dirs),
            "HOME": str(self.home),
            "STUB_LOG": str(self.log),
            "STUB_CURL_STDIN": str(self.curl_stdin),
            **env,
        }
        res = subprocess.run(
            [shutil.which("bash") or "/bin/bash", str(RESTART_SCRIPT), str(self.venv)],
            env=full_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        calls = self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []
        return res, calls

    RESTART_CALL = "systemctl --user restart ai-telegram-assistant.service"

    def test_restarts_a_running_service_after_the_synced_code_imports(self):
        res, calls = self._run()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(self.RESTART_CALL, calls)
        self.assertLess(calls.index("python import-check"), calls.index(self.RESTART_CALL))

    def test_keeps_the_running_service_when_the_synced_code_fails_to_import(self):
        res, calls = self._run(STUB_IMPORT_EXIT="1")
        self.assertEqual(res.returncode, 1)
        self.assertNotIn(self.RESTART_CALL, calls)
        self.assertIn("kept the running", res.stderr)

    def test_leaves_a_stopped_service_stopped(self):
        res, calls = self._run(STUB_ACTIVE="0")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn(self.RESTART_CALL, calls)
        self.assertIn("not running", res.stdout)

    def test_waits_while_agent_runs_are_in_progress(self):
        res, calls = self._run(STUB_RUNS="2")
        self.assertEqual(res.returncode, 75)
        self.assertNotIn(self.RESTART_CALL, calls)
        self.assertIn("2 runs in progress", res.stderr)

    def test_force_restarts_despite_runs_in_progress(self):
        res, calls = self._run(STUB_RUNS="2", AI_ASSISTANT_FORCE_RESTART="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(self.RESTART_CALL, calls)

    def test_an_unreachable_hub_does_not_block_the_restart(self):
        res, calls = self._run(STUB_CURL_FAIL="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(self.RESTART_CALL, calls)

    def test_sends_the_hub_token_on_stdin_not_in_argv(self):
        self._run()
        curl_calls = [c for c in calls_of(self.log) if c.startswith("curl ")]
        self.assertTrue(curl_calls)
        self.assertNotIn(self.TOKEN, " ".join(curl_calls))
        self.assertIn(f"Authorization: Bearer {self.TOKEN}", self.curl_stdin.read_text(encoding="utf-8"))

    def test_opt_out_skips_the_restart(self):
        res, calls = self._run(AI_ASSISTANT_NO_RESTART="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(calls, [])

    def test_skips_where_there_is_no_systemd(self):
        no_systemd = self.tmp / "no-systemd-bin"
        no_systemd.mkdir()
        for tool in ("sed", "tail", "cat", "tr"):
            found = shutil.which(tool)
            if found:
                (no_systemd / tool).symlink_to(found)
        res, calls = self._run(path_dirs=[no_systemd])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(calls, [])
        self.assertIn("no systemd", res.stdout)

    def test_sync_wrapper_restarts_and_the_command_is_installed(self):
        ai_wf = AI_WORKFLOW_NIX.read_text(encoding="utf-8")
        self.assertIn("./ai-assistant-restart.sh", ai_wf)
        self.assertIn('${aiAssistantRestartPkg}/bin/ai-assistant-restart "$VENV_DIR"', ai_wf)
        self.assertIn("aiAssistantRestartPkg\n", ai_wf.split("home.packages = [", 1)[1].split("];", 1)[0])


def calls_of(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


class AiHubDelegationAndDocsTest(unittest.TestCase):
    def test_gemini_and_claude_md_budget_and_parity(self):
        gemini_text = (REPO_ROOT / "GEMINI.md").read_text(encoding="utf-8")
        claude_text = (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(gemini_text), 10000)
        self.assertLessEqual(len(claude_text), 10000)
        self.assertEqual(
            gemini_text.splitlines()[1:],
            claude_text.splitlines()[1:],
            "GEMINI.md and CLAUDE.md diverged after line 1",
        )

    def test_nix_wrappers_delegate_to_ai_hub_without_stale_local_python_files(self):
        ai_wf = AI_WORKFLOW_NIX.read_text(encoding="utf-8")
        local_llm = LOCAL_LLM_NIX.read_text(encoding="utf-8")

        self.assertIn("AI_HUB_DIR", ai_wf)
        self.assertIn("ai_hub.ai_task", ai_wf)
        self.assertIn("ai_hub.ai_assistant", ai_wf)
        self.assertIn("AI_HUB_WEB_PORT=8425", ai_wf)
        self.assertIn("AI_HUB_DIR", local_llm)
        self.assertIn("ai_hub.qwen4_cli", local_llm)
        self.assertIn("ai_hub.qwen4_web", local_llm)
        self.assertIn("ai_hub.qwen4_obsidian", local_llm)
        self.assertIn("ai_hub.qwen4_lora_gguf", local_llm)
        self.assertIn("ai_hub.qwen4_obsidian_sft", local_llm)

        for stale_ref in (
            "./ai-assistant.py",
            "./ai-task.py",
            "./ai_evals.py",
            "./ai_eval_cases.json",
            "./qwen4-cli.py",
            "./qwen4_web.py",
            "./qwen4_obsidian.py",
            "./qwen4_obsidian_organize.py",
            "./qwen4_lora_gguf.py",
            "./qwen4_obsidian_sft.py",
        ):
            self.assertNotIn(stale_ref, ai_wf)
            self.assertNotIn(stale_ref, local_llm)

        migrated_files = (
            "ai-assistant.py",
            "ai-task.py",
            "ai_evals.py",
            "ai_eval_cases.json",
            "qwen4-cli.py",
            "qwen4_web.py",
            "qwen4_obsidian.py",
            "qwen4_obsidian_organize.py",
            "qwen4_lora_gguf.py",
            "qwen4_obsidian_sft.py",
        )
        for fname in migrated_files:
            self.assertFalse(
                (CORE_DIR / fname).exists(),
                f"Migrated file should not remain in dotfiles/nix/modules/core: {fname}",
            )

    def test_optional_local_ai_hub_offline_evals_against_dotfiles(self):
        ai_hub_src = Path(os.environ.get("AI_HUB_DIR", str(Path.home() / "workspace" / "ai-hub"))) / "src"
        if not (ai_hub_src / "ai_hub" / "ai_evals.py").is_file():
            self.skipTest(f"ai-hub checkout not present at {ai_hub_src.parent}")

        env = {**os.environ, "PYTHONPATH": f"{ai_hub_src}:{os.environ.get('PYTHONPATH', '')}".rstrip(":")}
        res = subprocess.run(
            [sys.executable, "-m", "ai_hub.ai_evals", "--repo-root", str(REPO_ROOT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS", res.stdout)

    def test_hyprland_and_waybar_ai_hub_integration(self):
        cfg_root = REPO_ROOT / "nix" / ".config"
        rules_lua = (cfg_root / "hypr" / "config" / "rules.lua").read_text(encoding="utf-8")
        binds_lua = (cfg_root / "hypr" / "config" / "binds.lua").read_text(encoding="utf-8")
        waybar_cfg = (cfg_root / "waybar" / "config.jsonc").read_text(encoding="utf-8")
        waybar_custom = (cfg_root / "waybar" / "modules" / "custom.jsonc").read_text(encoding="utf-8")
        waybar_style = (cfg_root / "waybar" / "style.css").read_text(encoding="utf-8")
        waybar_custom_css = (cfg_root / "waybar" / "style" / "custom.css").read_text(encoding="utf-8")

        self.assertIn("com\\\\.gentty\\\\.ai_hub", rules_lua)
        self.assertIn("AI Hub Quick", rules_lua)
        self.assertIn('mainMod .. " + A", hl.dsp.exec_cmd("ai-hub-toggle")', binds_lua)
        self.assertIn('mainMod .. " + CTRL + A", hl.dsp.exec_cmd("ai-hub-app")', binds_lua)
        self.assertIn('"custom/ai-hub"', waybar_cfg)
        self.assertIn('"exec": "ai-hub-waybar"', waybar_custom)
        self.assertIn('"on-click": "ai-hub-toggle"', waybar_custom)
        self.assertIn('"on-click-right": "ai-hub-app"', waybar_custom)
        self.assertIn("#custom-ai-hub", waybar_style)
        self.assertIn("#custom-ai-hub:hover", waybar_style)
        self.assertIn("#custom-ai-hub.idle", waybar_custom_css)
        self.assertIn("#custom-ai-hub.working", waybar_custom_css)
        self.assertIn("#custom-ai-hub.paced", waybar_custom_css)
        self.assertIn("#custom-ai-hub.offline", waybar_custom_css)

    def test_no_magpie_references_in_workflow_configs_or_docs(self):
        targets = [
            SANDBOX_SCRIPT,
            AI_WORKFLOW_NIX,
            CORE_DIR / "zsh-aliases.nix",
            REPO_ROOT / "ansible" / "roles" / "macos_home" / "templates" / "zshrc.j2",
            REPO_ROOT / "nix" / ".config" / "pi-hub-pack" / "AGENTS.md",
            REPO_ROOT / "nix" / ".config" / "pi-hub-pack" / "skills" / "gentoo-ai-hub-dev" / "SKILL.md",
            REPO_ROOT / "CLAUDE.md",
            REPO_ROOT / "GEMINI.md",
            *sorted((REPO_ROOT / "ansible" / "roles" / "macos_home" / "files" / "herdr-core" / "templates").glob("*.md")),
        ]
        for path in targets:
            text = path.read_text(encoding="utf-8")
            lower = text.lower()
            self.assertNotIn("magpie", lower, f"stale magpie reference in {path}")
            self.assertNotIn("127.0.0.1:3425", lower, f"stale magpie port in {path}")
            self.assertNotIn("group/claude-fable", lower, f"stale magpie routing group in {path}")


if __name__ == "__main__":
    unittest.main()
