"""Regression tests for AI sandbox, task orchestrator, and Telegram assistant guardrails."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

CORE_DIR = Path(__file__).resolve().parents[1] / "modules" / "core"
SANDBOX_SCRIPT = CORE_DIR / "ai-sandbox.sh"
TASK_SCRIPT = CORE_DIR / "ai-task.py"
ASSISTANT_SCRIPT = CORE_DIR / "ai-assistant.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ai_task = _load_module("dotfiles_ai_task", TASK_SCRIPT)
ai_assistant = _load_module("dotfiles_ai_assistant", ASSISTANT_SCRIPT)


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
            "AI_SANDBOX_SKIP_MAGPIE_CONFIG": "1",
            "SECRET_LEAK_TEST": "SHOULD_NOT_PASS_THROUGH",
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
            'test -z "${SSH_AUTH_SOCK:-}"\n'
            'test "${HC_TERMINAL_ID:-}" = "t99"\n'
            'test "${TERM_PROGRAM:-}" = "herdr"\n'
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


class AiTaskTest(unittest.TestCase):
    def test_task_id_validation(self):
        self.assertEqual(ai_task.validate_task_id("fix-auth_01.a"), "fix-auth_01.a")
        for bad in ("", "../escape", "bad space", "a/b"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ai_task.validate_task_id(bad)

    def test_codex_command_includes_no_daemon(self):
        cmd = ai_task.agent_command("codex", "inspect bug")
        self.assertIn("--no-daemon", cmd)
        self.assertEqual(cmd[-1], "inspect bug")

    def test_agy_command_uses_official_sandbox_and_interactive_prompt(self):
        cmd = ai_task.agent_command("agy", "audit repo")
        self.assertEqual(cmd[0], "agy")
        self.assertIn("--sandbox", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(cmd[-2:], ["-i", "audit repo"])

    def test_normalize_machine(self):
        for local_alias in (None, "", "hub", "local", "desktop", "@hub", "@LOCAL"):
            self.assertIsNone(ai_task.normalize_machine(local_alias))
        self.assertEqual(ai_task.normalize_machine("laptop"), "laptop")
        self.assertEqual(ai_task.normalize_machine("@imac"), "imac")
        self.assertEqual(ai_task.normalize_machine("IMAC"), "imac")
        for bad in ("../escape", "bad host", "a/b"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ai_task.normalize_machine(bad)

    def test_terminal_name_normalization_meets_herdr_rules(self):
        import re

        for raw in (
            "Task.01_UPPER",
            "very-long-task-identifier-exceeding-thirty-two-characters-total",
            "fix..dots",
        ):
            with self.subTest(raw=raw):
                name = ai_task.terminal_name_for(raw)
                self.assertLessEqual(len(name), 32)
                self.assertRegex(name, r"^[a-z0-9][a-z0-9_-]*$")

    def test_worktree_lifecycle(self):
        with tempfile.TemporaryDirectory(prefix="ai-task-test-") as td:
            base = Path(td).resolve()
            repo = base / "demo"
            wt_root = base / "worktrees"
            repo.mkdir()
            env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
            subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "init",
                ],
                env=env,
                check=True,
            )
            wt = ai_task.ensure_worktree(repo, "t1", wt_root, None)
            self.assertTrue(wt.is_dir())
            self.assertEqual(wt.name, "demo-t1")
            branch = subprocess.check_output(
                ["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"],
                env=env,
                text=True,
            ).strip()
            self.assertEqual(branch, "ai/t1")


class AiAssistantGuardrailTest(unittest.TestCase):
    def test_whitelist_auth(self):
        allowed = ai_assistant.parse_allowed_user_ids("12345, 67890")
        self.assertTrue(ai_assistant.is_authorized_user(12345, allowed))
        self.assertTrue(ai_assistant.is_authorized_user(67890, allowed))
        self.assertFalse(ai_assistant.is_authorized_user(99999, allowed))
        self.assertFalse(ai_assistant.is_authorized_user(None, allowed))
        self.assertFalse(ai_assistant.is_authorized_user(12345, frozenset()))

    def test_classify_risk_high_vs_readonly(self):
        for dangerous, expected_label in (
            ("Please run git push origin main", "git_push"),
            ("Run rm -rf ~/tmp/old", "file_delete"),
            ("Please send an email to alice@example.com", "send_email"),
            ("Please delete the file report.pdf", "file_delete"),
            ("Please cancel the meeting tomorrow at 3pm", "calendar_write"),
            ("Run sudo systemctl restart sshd", "system_mutation"),
        ):
            with self.subTest(dangerous=dangerous):
                is_risky, reasons = ai_assistant.classify_risk(dangerous)
                self.assertTrue(is_risky)
                self.assertIn(expected_label, reasons)

        for safe in (
            "What meetings do I have this afternoon?",
            "Summarize the key points of this article",
            "Check my important unread emails from yesterday",
            "Search my Obsidian notes about Gentoo",
        ):
            with self.subTest(safe=safe):
                is_risky, reasons = ai_assistant.classify_risk(safe)
                self.assertFalse(is_risky, f"Unexpected risk {reasons} for {safe!r}")

    def test_pending_action_store_security_and_ttl(self):
        store = ai_assistant.PendingActionStore(ttl_seconds=60.0)
        action = store.create(user_id=1001, prompt="git push origin main", reasons=["git_push"], now=100.0)

        # Wrong user cannot consume or cancel
        self.assertIsNone(store.consume(action.token, user_id=2002, now=110.0))
        self.assertFalse(store.cancel(action.token, user_id=2002, now=110.0))

        # Whitelisted owner can consume exactly once within TTL
        consumed = store.consume(action.token, user_id=1001, now=120.0)
        self.assertIsNotNone(consumed)
        self.assertEqual(consumed.prompt, "git push origin main")
        self.assertIsNone(store.consume(action.token, user_id=1001, now=121.0))

        # Expired token is rejected
        expiring = store.create(user_id=1001, prompt="rm -rf /tmp/foo", reasons=["file_delete"], now=200.0)
        self.assertIsNone(store.consume(expiring.token, user_id=1001, now=261.0))

        # Cancel removes pending action
        cancelable = store.create(user_id=1001, prompt="send email to team", reasons=["send_email"], now=300.0)
        self.assertTrue(store.cancel(cancelable.token, user_id=1001, now=310.0))
        self.assertIsNone(store.consume(cancelable.token, user_id=1001, now=311.0))

        # Sandbox task pending action preserves kind, agent, and metadata
        task_action = store.create(
            user_id=1001,
            prompt="Add missing unit tests",
            reasons=["sandbox_coding_task"],
            now=400.0,
            kind="sandbox_task",
            agent="gemini",
            metadata={"repo": "/tmp/dotfiles", "task_id": "tg-1204-0015-abcd"},
        )
        got = store.consume(task_action.token, user_id=1001, now=410.0)
        self.assertIsNotNone(got)
        self.assertEqual(got.kind, "sandbox_task")
        self.assertEqual(got.agent, "gemini")
        self.assertEqual(got.metadata["task_id"], "tg-1204-0015-abcd")

    def test_parse_agent_prefix(self):
        self.assertEqual(
            ai_assistant.parse_agent_prefix("@agy audit repository architecture"),
            ("agy", "audit repository architecture"),
        )
        self.assertEqual(
            ai_assistant.parse_agent_prefix("@gemini analyze this paper"),
            ("gemini", "analyze this paper"),
        )
        self.assertEqual(
            ai_assistant.parse_agent_prefix("use codex to review this algorithm"),
            ("codex", "to review this algorithm"),
        )
        self.assertEqual(
            ai_assistant.parse_agent_prefix("ask claude check today's meetings"),
            ("claude", "check today's meetings"),
        )
        self.assertEqual(ai_assistant.parse_agent_prefix("Codex: compare A vs B"), ("codex", "compare A vs B"))
        self.assertEqual(
            ai_assistant.parse_agent_prefix("What is the weather today"),
            (None, "What is the weather today"),
        )

    def test_parse_task_command_and_voice_intent(self):
        explicit = ai_assistant.parse_task_command_args("dotfiles gemini audit nix modules")
        self.assertEqual(explicit.repo_name, "dotfiles")
        self.assertEqual(explicit.agent, "gemini")
        self.assertEqual(explicit.prompt, "audit nix modules")

        implicit = ai_assistant.parse_task_command_args("dotfiles bump waybar font size", default_agent="codex")
        self.assertEqual(implicit.repo_name, "dotfiles")
        self.assertEqual(implicit.agent, "codex")
        self.assertEqual(implicit.prompt, "bump waybar font size")

        for bad in ("", "dotfiles", "dotfiles claude"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ai_assistant.parse_task_command_args(bad)

        voice = ai_assistant.parse_voice_task_intent("dispatch dotfiles with codex refactor helper script")
        self.assertIsNotNone(voice)
        self.assertEqual(voice.repo_name, "dotfiles")
        self.assertEqual(voice.agent, "codex")
        self.assertEqual(voice.prompt, "refactor helper script")

        voice_default = ai_assistant.parse_voice_task_intent(
            "sandbox task fluxo fix failing tests", default_agent="claude"
        )
        self.assertIsNotNone(voice_default)
        self.assertEqual(voice_default.repo_name, "fluxo")
        self.assertEqual(voice_default.agent, "claude")
        self.assertEqual(voice_default.prompt, "fix failing tests")

        explicit_agy = ai_assistant.parse_task_command_args("dotfiles agy audit nix modules")
        self.assertEqual(explicit_agy.repo_name, "dotfiles")
        self.assertEqual(explicit_agy.agent, "agy")
        self.assertEqual(explicit_agy.prompt, "audit nix modules")

        voice_agy = ai_assistant.parse_voice_task_intent("dispatch dotfiles with agy inspect modules")
        self.assertIsNotNone(voice_agy)
        self.assertEqual(voice_agy.repo_name, "dotfiles")
        self.assertEqual(voice_agy.agent, "agy")
        self.assertEqual(voice_agy.prompt, "inspect modules")
        self.assertIsNone(voice_agy.machine)

        remote_imac = ai_assistant.parse_task_command_args("@imac iOS claude fix build")
        self.assertEqual(remote_imac.machine, "imac")
        self.assertEqual(remote_imac.repo_name, "iOS")
        self.assertEqual(remote_imac.agent, "claude")
        self.assertEqual(remote_imac.prompt, "fix build")

        remote_laptop = ai_assistant.parse_task_command_args(
            "@laptop dotfiles check config", default_agent="codex"
        )
        self.assertEqual(remote_laptop.machine, "laptop")
        self.assertEqual(remote_laptop.repo_name, "dotfiles")
        self.assertEqual(remote_laptop.agent, "codex")
        self.assertEqual(remote_laptop.prompt, "check config")

        local_hub = ai_assistant.parse_task_command_args("@hub dotfiles agy audit")
        self.assertIsNone(local_hub.machine)
        self.assertEqual(local_hub.repo_name, "dotfiles")
        self.assertEqual(local_hub.agent, "agy")
        self.assertEqual(local_hub.prompt, "audit")

        with self.assertRaises(ValueError):
            ai_assistant.parse_task_command_args("@imac")

        voice_remote_imac = ai_assistant.parse_voice_task_intent(
            "dispatch on imac iOS with agy inspect"
        )
        self.assertIsNotNone(voice_remote_imac)
        self.assertEqual(voice_remote_imac.machine, "imac")
        self.assertEqual(voice_remote_imac.repo_name, "iOS")
        self.assertEqual(voice_remote_imac.agent, "agy")
        self.assertEqual(voice_remote_imac.prompt, "inspect")

        voice_remote_laptop = ai_assistant.parse_voice_task_intent(
            "dispatch @laptop dotfiles with codex check config"
        )
        self.assertIsNotNone(voice_remote_laptop)
        self.assertEqual(voice_remote_laptop.machine, "laptop")
        self.assertEqual(voice_remote_laptop.repo_name, "dotfiles")
        self.assertEqual(voice_remote_laptop.agent, "codex")
        self.assertEqual(voice_remote_laptop.prompt, "check config")

        self.assertIsNone(ai_assistant.parse_voice_task_intent("dispatch on imac iOS"))
        self.assertIsNone(ai_assistant.parse_voice_task_intent("Check my calendar for this afternoon"))

    def test_resolve_workspace_repo_security_and_matching(self):
        with tempfile.TemporaryDirectory(prefix="ai-ws-test-") as td:
            ws = Path(td).resolve()
            (ws / "dotfiles" / ".git").mkdir(parents=True)
            (ws / "TokenEconomizer" / ".git").mkdir(parents=True)
            (ws / "not-a-repo").mkdir()

            self.assertEqual(ai_assistant.resolve_workspace_repo("dotfiles", ws), ws / "dotfiles")
            self.assertEqual(
                ai_assistant.resolve_workspace_repo("tokeneconomizer", ws),
                ws / "TokenEconomizer",
            )
            self.assertEqual(ai_assistant.list_workspace_repos(ws), ["dotfiles", "TokenEconomizer"])

            for bad in ("../etc", "dotfiles/sub", "..", "not-a-repo", "missing-repo"):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        ai_assistant.resolve_workspace_repo(bad, ws)

    def test_bot_commands_valid_for_telegram_menu(self):
        cmds = ai_assistant.BOT_COMMANDS
        self.assertGreater(len(cmds), 0)
        self.assertLessEqual(len(cmds), 100)
        seen = set()
        for name, desc in cmds:
            self.assertRegex(name, r"^[a-z0-9_]{1,32}$")
            self.assertNotIn(name, seen)
            seen.add(name)
            self.assertTrue(1 <= len(desc) <= 256)
        for required in ("menu", "quota", "usage", "claude", "agy", "gemini", "codex", "task", "machines"):
            self.assertIn(required, seen)
        self.assertEqual(len(cmds), 18)

    def test_format_quota_entries(self):
        sample = [
            {
                "provider": "claude",
                "name": "Claude Code",
                "plan": "max",
                "windows": [
                    {
                        "name": "5 hours",
                        "used": 13,
                        "remaining": 87,
                        "resetsAt": "2026-12-04T03:39:00+08:00",
                    },
                    {
                        "name": "7 days",
                        "used": 53,
                        "remaining": 47,
                        "resetsAt": "2026-12-08T01:59:00+08:00",
                    },
                ],
            },
            {
                "provider": "codex",
                "name": "ChatGPT",
                "plan": "plus",
                "windows": [
                    {
                        "name": "7 days",
                        "used": 0,
                        "remaining": 100,
                        "resetsAt": "2026-12-11T00:35:40+08:00",
                    }
                ],
            },
            {
                "provider": "gemini",
                "name": "Gemini CLI",
                "windows": [],
                "error": "Gemini CLI: You do not have a valid license (#3501)",
            },
        ]
        rendered = ai_assistant.format_quota_entries(sample)
        self.assertIn("Claude Code (max)", rendered)
        self.assertIn("Used 13% | Remaining 87%", rendered)
        self.assertIn("█", rendered)
        self.assertIn("░", rendered)
        self.assertIn("ChatGPT (plus)", rendered)
        self.assertIn("Used 0% | Remaining 100%", rendered)
        self.assertIn("Use official /agy", rendered)
        self.assertNotIn("magpie accounts add antigravity", rendered)

    def test_ai_assistant_contains_no_chinese_characters(self):
        import re

        source = ASSISTANT_SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]", source)
        self.assertIsNone(match, f"Found unexpected CJK/full-width character: {match!r}")
        self.assertIn("English", ai_assistant.DEFAULT_DAILY_BRIEFING_PROMPT)
        self.assertIn("Reply in English", ai_assistant.READONLY_SYSTEM_PROMPT)

    def test_agy_stream_runner_parses_ndjson_and_writes_clean_response(self):
        import io
        import json
        from unittest import mock

        with tempfile.TemporaryDirectory(prefix="ai-agy-stream-") as td:
            base = Path(td)
            fake_agy = base / "fake-agy"
            fake_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'event': 'init', 'conversation_id': 'conv12345678', 'init': {'cwd': '/tmp'}}))\n"
                "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'step_type': 'planner', 'state': 'RUNNING'}}))\n"
                "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'Hello from agy in Herdr!'}}))\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)
            req = base / "req.json"
            resp = base / "resp.txt"
            req.write_text(
                json.dumps({"prompt": "hi", "mode": "plan", "skip_permissions": False, "timeout": 30}),
                encoding="utf-8",
            )
            captured = io.StringIO()
            with mock.patch("sys.stdout", captured):
                rc = ai_assistant.run_agy_stream_runner(req, resp, agy_bin=str(fake_agy))
            self.assertEqual(rc, 0)
            self.assertEqual(resp.read_text(encoding="utf-8"), "Hello from agy in Herdr!")
            terminal_out = captured.getvalue()
            self.assertIn("\x1b]7501;state=working\x1b\\", terminal_out)
            self.assertIn("\x1b]7501;state=done\x1b\\", terminal_out)
            self.assertIn("[step 1] planner -> RUNNING", terminal_out)

    def test_build_telegram_request_forces_ipv4_and_generous_timeouts(self):
        try:
            import telegram.request  # noqa: F401
        except ImportError:
            self.skipTest("python-telegram-bot is installed in ai-assistant venv only")
        req = ai_assistant.build_telegram_request(read_timeout=30.0)
        self.assertGreaterEqual(req._client._timeout.connect, 20.0)
        self.assertGreaterEqual(req._client._timeout.read, 30.0)
        self.assertGreaterEqual(req._client._timeout.pool, 15.0)
        pool = req._client._transport._pool
        self.assertEqual(pool._local_address, "0.0.0.0")
        self.assertGreaterEqual(pool._retries, 3)

    def test_retry_telegram_call_retries_transient_timeout_and_preserves_fatal_errors(self):
        import asyncio

        class TimedOut(Exception):
            pass

        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise TimedOut("Timed out")
            return "ok"

        result = asyncio.run(ai_assistant.retry_telegram_call(flaky, attempts=3, base_delay=0.01))
        self.assertEqual(result, "ok")
        self.assertEqual(calls["n"], 3)

        fatal_calls = {"n": 0}

        async def fatal():
            fatal_calls["n"] += 1
            raise ValueError("bad request")

        with self.assertRaises(ValueError):
            asyncio.run(ai_assistant.retry_telegram_call(fatal, attempts=3, base_delay=0.01))
        self.assertEqual(fatal_calls["n"], 1)

    def test_agent_override_preserves_task_dispatch_intent(self):
        req = ai_assistant.parse_voice_task_intent("dispatch dotfiles fix zsh alias", default_agent="agy")
        self.assertIsNotNone(req)
        self.assertEqual(req.repo_name, "dotfiles")
        self.assertEqual(req.agent, "agy")
        self.assertEqual(req.prompt, "fix zsh alias")


if __name__ == "__main__":
    unittest.main()
