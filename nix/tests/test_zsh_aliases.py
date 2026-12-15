"""Exercise the evaluated Nix aliases in Zsh with real temporary Git repositories.

Run with: python3 nix/tests/test_zsh_aliases.py
Requires nix, zsh, and git. The dotfiles-git-commit executable is mocked; no AI requests are made.
"""

import hashlib
import json
import os
from pathlib import Path
import pty
import select
import shlex
import subprocess
import sys
import tempfile
import unittest


class GitAliasesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        nix_dir = Path(__file__).resolve().parents[1]
        nix_script = Path(__file__).resolve().parents[2] / "scripts/nix.sh"
        config = json.loads(subprocess.check_output([
            "bash", str(nix_script), "eval", "--impure", "--json", "--expr",
            "(import ./modules/core/zsh-aliases.nix {}).programs.zsh",
        ], cwd=nix_dir, text=True))
        cls.source = "\n".join(
            f"alias {name}={shlex.quote(value)}"
            for name, value in config.get("shellAliases", {}).items()
        ) + "\n" + config.get("initContent", "") + "\n"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zsh-aliases-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.repo = self.base / "repo with spaces and 'quotes'"
        self.nested = self.repo / "nested"
        self.nested.mkdir(parents=True)
        self.calls = self.base / "calls.jsonl"
        mock_bin = self.base / "bin"
        mock_bin.mkdir()
        helper = mock_bin / "dotfiles-git-commit"
        helper.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['COMMIT_TEST_CALLS'], 'a') as calls:\n"
            "    calls.write(json.dumps({'cwd': os.getcwd(), 'args': sys.argv[1:]}) + '\\n')\n"
            "sys.exit(int(os.environ.get('COMMIT_TEST_EXIT', '0')))\n"
        )
        helper.chmod(0o755)
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("GIT_")
        }
        self.env.update(
            PATH=str(mock_bin) + os.pathsep + os.environ["PATH"],
            COMMIT_TEST_CALLS=str(self.calls),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
        )
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], env=self.env, text=True,
        )

    def run_alias(self, script, cwd=None, **env):
        script_file = self.base / "invocation.zsh"
        script_file.write_text(self.source + script + "\n")
        return subprocess.run(
            ["zsh", "-f", str(script_file)],
            cwd=cwd or self.nested, env={**self.env, **env},
            text=True, capture_output=True,
        )

    def read_calls(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def test_nested_directory_and_argument_forwarding(self):
        for name, expected_mode in (("aic", "all"), ("aim", "grouped")):
            with self.subTest(alias=name):
                result = self.run_alias(
                    f'{name} --model "test model"\nprintf "%s" "$PWD"'
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, str(self.nested))
                self.assertTrue(self.read_calls(), result.stderr)
                call = self.read_calls()[-1]
                self.assertEqual(call["cwd"], str(self.repo))
                self.assertEqual(
                    call["args"],
                    ["--mode", expected_mode, "--repo", str(self.repo), "--model", "test model"],
                )

    def test_non_repository_does_not_launch_agent(self):
        for name in ("aic", "aim"):
            with self.subTest(alias=name):
                result = self.run_alias(name, cwd=self.base)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.read_calls(), [])

    def test_agent_failure_is_returned(self):
        for name in ("aic", "aim"):
            with self.subTest(alias=name):
                result = self.run_alias(name, COMMIT_TEST_EXIT="37")
                self.assertEqual(result.returncode, 37, result.stderr)

    def test_grouped_commits_reject_existing_index_without_changing_it(self):
        (self.repo / "staged.txt").write_text("already staged\n")
        self.git("add", "staged.txt")
        (self.repo / "staged.txt").write_text("additional unstaged changes\n")
        (self.repo / "untracked.txt").write_text("untracked\n")
        before = [self.git(*args) for args in (
            ("status", "--porcelain"), ("diff",), ("diff", "--cached"),
        )]
        result = self.run_alias("aim")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("staged changes", result.stderr)
        self.assertEqual(self.read_calls(), [])
        after = [self.git(*args) for args in (
            ("status", "--porcelain"), ("diff",), ("diff", "--cached"),
        )]
        self.assertEqual(before, after)

    def test_single_commit_accepts_existing_index(self):
        (self.repo / "staged.txt").write_text("already staged\n")
        self.git("add", "staged.txt")
        result = self.run_alias("aic")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.read_calls()), 1)

    def test_linked_worktree_uses_its_own_root(self):
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "--allow-empty", "-qm", "Initial commit")
        worktree = self.base / "linked worktree"
        self.git("worktree", "add", "-qb", "test-worktree", str(worktree))
        nested = worktree / "nested"
        nested.mkdir()
        for name, expected_mode in (("aic", "all"), ("aim", "grouped")):
            with self.subTest(alias=name):
                result = self.run_alias(name, cwd=nested)
                self.assertEqual(result.returncode, 0, result.stderr)
                call = self.read_calls()[-1]
                self.assertEqual(call["cwd"], str(worktree))
                self.assertEqual(
                    call["args"],
                    ["--mode", expected_mode, "--repo", str(worktree)],
                )

    def test_eza_aliases_accept_positional_paths(self):
        eza_calls = self.base / "eza-calls.jsonl"
        mock_eza = self.base / "bin/eza"
        mock_eza.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['EZA_TEST_CALLS'], 'a') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        )
        mock_eza.chmod(0o755)
        result = self.run_alias(
            "setopt aliases\nl target-dir\nls target-dir",
            EZA_TEST_CALLS=str(eza_calls),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        recorded = [json.loads(line) for line in eza_calls.read_text().splitlines()]
        self.assertEqual(
            recorded,
            [
                ["-al", "--icons=auto", "target-dir"],
                ["--grid", "--color=auto", "--icons=auto", "--all", "target-dir"],
            ],
        )


class HerdrInteractiveAgentAliasesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        nix_dir = Path(__file__).resolve().parents[1]
        config = json.loads(subprocess.check_output([
            "nix", "eval", "--impure", "--json", "--expr",
            "(import ./modules/core/zsh-aliases.nix {}).programs.zsh",
        ], cwd=nix_dir, text=True))
        cls.source = "\n".join(
            f"alias {name}={shlex.quote(value)}"
            for name, value in config.get("shellAliases", {}).items()
        ) + "\n" + config.get("initContent", "") + "\n"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zsh-herdr-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.work = self.base / "DemoRepo"
        self.work.mkdir()
        self.calls = self.base / "agent_calls.jsonl"
        self.mock_bin = self.base / "bin"
        self.mock_bin.mkdir()

        mock_hc = self.mock_bin / "hc"
        mock_hc.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "with open(os.environ['AGENT_TEST_CALLS'], 'a') as f:\n"
            "    f.write(json.dumps({'tool': 'hc', 'args': args}) + '\\n')\n"
            "if args[:2] == ['ls', '--json']:\n"
            "    print(json.dumps({'terminals': []}))\n"
            "elif args and args[0] == 'run':\n"
            "    print(json.dumps({'address': 't42', 'name': 'agy-demorepo'}))\n"
            "sys.exit(0)\n"
        )
        mock_hc.chmod(0o755)

        mock_agy = self.mock_bin / "agy"
        mock_agy.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['AGENT_TEST_CALLS'], 'a') as f:\n"
            "    f.write(json.dumps({'tool': 'agy', 'args': sys.argv[1:]}) + '\\n')\n"
            "sys.exit(0)\n"
        )
        mock_agy.chmod(0o755)

        mock_claude = self.mock_bin / "claude"
        mock_claude.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['AGENT_TEST_CALLS'], 'a') as f:\n"
            "    f.write(json.dumps({'tool': 'claude', 'args': sys.argv[1:]}) + '\\n')\n"
            "sys.exit(0)\n"
        )
        mock_claude.chmod(0o755)

        mock_pi = self.mock_bin / "pi"
        mock_pi.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "with open(os.environ['AGENT_TEST_CALLS'], 'a') as f:\n"
            "    f.write(json.dumps({'tool': 'pi', 'args': sys.argv[1:]}) + '\\n')\n"
            "sys.exit(0)\n"
        )
        mock_pi.chmod(0o755)

        mock_magpie = self.mock_bin / "magpie"
        mock_magpie.write_text(
            f"#!{sys.executable}\n"
            "import os\n"
            "if os.environ.get('MOCK_MAGPIE_REMOTE') == '1':\n"
            "    print('  hub/group/claude-fable  claude-fable')\n"
            "else:\n"
            "    print('  group/claude-fable  claude-fable')\n"
        )
        mock_magpie.chmod(0o755)

        self.env = {
            **os.environ,
            "PATH": str(self.mock_bin) + os.pathsep + os.environ["PATH"],
            "AGENT_TEST_CALLS": str(self.calls),
        }
        self.env.pop("HC_TERMINAL_ID", None)
        self.env.pop("HC_BYPASS", None)

    def read_calls(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def run_in_pty(self, script: str, extra_env: dict[str, str] | None = None) -> int:
        script_file = self.base / "pty_run.zsh"
        script_file.write_text(self.source + script + "\n")
        master_fd, slave_fd = pty.openpty()
        env = {**self.env, **(extra_env or {})}
        proc = subprocess.Popen(
            ["zsh", "-f", str(script_file)],
            cwd=self.work,
            env=env,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
        os.close(slave_fd)
        try:
            while True:
                ready, _, _ = select.select([master_fd], [], [], 0.2)
                if ready:
                    try:
                        chunk = os.read(master_fd, 4096)
                        if not chunk:
                            break
                    except OSError:
                        break
                elif proc.poll() is not None:
                    break
            return proc.wait(timeout=10)
        finally:
            os.close(master_fd)

    def test_interactive_pty_agyf_runs_through_herdr_and_attaches(self):
        rc = self.run_in_pty("agyf")
        self.assertEqual(rc, 0)
        calls = self.read_calls()
        self.assertTrue(any(c["tool"] == "hc" and c["args"][0] == "run" for c in calls), calls)
        run_call = next(c for c in calls if c["tool"] == "hc" and c["args"][0] == "run")
        self.assertIn("--bg", run_call["args"])
        self.assertIn("--keep", run_call["args"])
        self.assertIn("agy-demorepo", run_call["args"])
        expected_space = "sp" + hashlib.sha256(str(self.work).encode("utf-8")).hexdigest()[:32]
        self.assertIn(f"herdr.space={expected_space}", run_call["args"])
        self.assertEqual(run_call["args"][-2:], ["agy", "--dangerously-skip-permissions"])
        self.assertEqual(calls[-1], {"tool": "hc", "args": ["attach", "t42"]})

    def test_oneshot_subcommand_and_bypass_invoke_agy_directly(self):
        for label, cmd, extra_env in (
            ("print_flag", 'agy -p "hello"', None),
            ("usage_subcmd", "agy usage", None),
            ("inside_herdr", "agyf", {"HC_TERMINAL_ID": "t9"}),
            ("explicit_bypass", "agyf", {"HC_BYPASS": "1"}),
        ):
            with self.subTest(case=label):
                if self.calls.exists():
                    self.calls.unlink()
                rc = self.run_in_pty(cmd, extra_env=extra_env)
                self.assertEqual(rc, 0)
                calls = self.read_calls()
                self.assertEqual(len(calls), 1, calls)
                self.assertEqual(calls[0]["tool"], "agy")

    def test_interactive_pty_claude_fable_and_fabel_aliases(self):
        for cmd in ("claude-fable", "claude-fabel", "claudefable"):
            with self.subTest(cmd=cmd):
                if self.calls.exists():
                    self.calls.unlink()
                rc = self.run_in_pty(cmd)
                self.assertEqual(rc, 0)
                calls = self.read_calls()
                run_call = next(c for c in calls if c["tool"] == "hc" and c["args"][0] == "run")
                self.assertEqual(
                    run_call["args"][-4:],
                    ["claude", "--model", "group/claude-fable", "--dangerously-skip-permissions"],
                )
                self.assertEqual(calls[-1], {"tool": "hc", "args": ["attach", "t42"]})

        # Remote Magpie exposing hub/group/claude-fable auto-selects hub/group/claude-fable.
        if self.calls.exists():
            self.calls.unlink()
        rc = self.run_in_pty("claude-fabel", extra_env={"MOCK_MAGPIE_REMOTE": "1"})
        self.assertEqual(rc, 0)
        calls = self.read_calls()
        run_call = next(c for c in calls if c["tool"] == "hc" and c["args"][0] == "run")
        self.assertEqual(
            run_call["args"][-4:],
            ["claude", "--model", "hub/group/claude-fable", "--dangerously-skip-permissions"],
        )

    def test_interactive_pty_pi_runs_through_herdr_and_bypasses_non_interactive(self):
        rc = self.run_in_pty("pi")
        self.assertEqual(rc, 0)
        calls = self.read_calls()
        run_call = next(c for c in calls if c["tool"] == "hc" and c["args"][0] == "run")
        self.assertIn("--bg", run_call["args"])
        self.assertIn("--keep", run_call["args"])
        self.assertIn("pi-demorepo", run_call["args"])
        self.assertIn("agent=pi", run_call["args"])
        self.assertEqual(run_call["args"][-1:], ["pi"])
        self.assertEqual(calls[-1], {"tool": "hc", "args": ["attach", "t42"]})

        # Value-taking option (`--model list`) does not falsely trigger subcommand bypass.
        if self.calls.exists():
            self.calls.unlink()
        rc = self.run_in_pty("pi --model list")
        self.assertEqual(rc, 0)
        calls = self.read_calls()
        run_call = next(c for c in calls if c["tool"] == "hc" and c["args"][0] == "run")
        self.assertEqual(run_call["args"][-3:], ["pi", "--model", "list"])

        # Non-interactive Pi flags/subcommands and bypass vars invoke pi directly.
        for label, cmd, extra_env in (
            ("print_flag", 'pi -p "hello"', None),
            ("mode_json", 'pi --mode json "hello"', None),
            ("mode_rpc_eq", "pi --mode=rpc", None),
            ("list_models", "pi --list-models", None),
            ("list_subcmd", "pi list", None),
            ("auth_subcmd", "pi auth check", None),
            ("inside_herdr", "pi", {"HC_TERMINAL_ID": "t9"}),
            ("explicit_bypass", "pi", {"HC_BYPASS": "1"}),
        ):
            with self.subTest(case=label):
                if self.calls.exists():
                    self.calls.unlink()
                rc = self.run_in_pty(cmd, extra_env=extra_env)
                self.assertEqual(rc, 0)
                calls = self.read_calls()
                self.assertEqual(len(calls), 1, calls)
                self.assertEqual(calls[0]["tool"], "pi")

    def test_interactive_pty_pif_passes_approve_and_skip_permissions(self):
        rc = self.run_in_pty("pif")
        self.assertEqual(rc, 0)
        calls = self.read_calls()
        run_call = next(c for c in calls if c["tool"] == "hc" and c["args"][0] == "run")
        self.assertIn("pi-demorepo", run_call["args"])
        self.assertIn("agent=pi", run_call["args"])
        self.assertEqual(
            run_call["args"][-3:],
            ["pi", "--approve", "--dangerously-skip-permissions"],
        )
        self.assertEqual(calls[-1], {"tool": "hc", "args": ["attach", "t42"]})

        # Forwarding extra arguments keeps both default flags before user arguments.
        if self.calls.exists():
            self.calls.unlink()
        rc = self.run_in_pty("pif --model list")
        self.assertEqual(rc, 0)
        calls = self.read_calls()
        run_call = next(c for c in calls if c["tool"] == "hc" and c["args"][0] == "run")
        self.assertEqual(
            run_call["args"][-5:],
            ["pi", "--approve", "--dangerously-skip-permissions", "--model", "list"],
        )

        # Non-interactive/bypass runs still forward --approve --dangerously-skip-permissions.
        for label, cmd, extra_env, expected_tail in (
            (
                "print_flag",
                'pif -p "hello"',
                None,
                ["--approve", "--dangerously-skip-permissions", "-p", "hello"],
            ),
            (
                "explicit_bypass",
                "pif",
                {"HC_BYPASS": "1"},
                ["--approve", "--dangerously-skip-permissions"],
            ),
        ):
            with self.subTest(case=label):
                if self.calls.exists():
                    self.calls.unlink()
                rc = self.run_in_pty(cmd, extra_env=extra_env)
                self.assertEqual(rc, 0)
                calls = self.read_calls()
                self.assertEqual(len(calls), 1, calls)
                self.assertEqual(calls[0]["tool"], "pi")
                self.assertEqual(calls[0]["args"], expected_tail)


if __name__ == "__main__":
    unittest.main()
