"""Exercise nix/modules/core/git-commit.py against real Git repos and a mock Ollama server."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

CLI_SCRIPT = Path(__file__).resolve().parents[1] / "modules/core/git-commit.py"


class MockOllamaServer:
    def __init__(self, responses: list[dict | tuple[int, dict]]) -> None:
        self.responses = list(responses)
        self.requests: list[dict] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/api/version":
                    body = json.dumps({"version": "0.35.1"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self) -> None:
                if self.path != "/api/chat":
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                parent.requests.append(payload)
                resp_obj = parent.responses.pop(0) if parent.responses else {}
                if isinstance(resp_obj, tuple):
                    status_code, err_payload = resp_obj
                    body = json.dumps(err_payload).encode("utf-8")
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = json.dumps(
                    {"message": {"role": "assistant", "content": json.dumps(resp_obj)}}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "MockOllamaServer":
        self._thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._server.shutdown()
        self._server.server_close()


class GitCommitCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="git-commit-cli-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.repo = self.base / "repo with spaces and 'quotes'"
        self.repo.mkdir()
        self.env = {
            key: val for key, val in os.environ.items() if not key.startswith("GIT_")
        }
        self.env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_AUTHOR_NAME="Test User",
            GIT_AUTHOR_EMAIL="test@example.invalid",
            GIT_COMMITTER_NAME="Test User",
            GIT_COMMITTER_EMAIL="test@example.invalid",
        )
        self.git("init", "-q")

    def git(self, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], env=self.env, text=True
        )

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CLI_SCRIPT), *args],
            cwd=self.repo,
            env=self.env,
            text=True,
            capture_output=True,
        )

    def test_clean_repo_creates_no_commit_and_makes_no_llm_calls(self) -> None:
        with MockOllamaServer([]) as server:
            for mode in ("all", "grouped"):
                with self.subTest(mode=mode):
                    res = self.run_cli(
                        "--mode", mode, "--repo", str(self.repo), "--host", server.url
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn("Nothing to commit", res.stderr)
            self.assertEqual(server.requests, [])

    def test_all_mode_initial_commit_before_head_exists(self) -> None:
        (self.repo / "staged.py").write_text("x = 1\n")
        self.git("add", "staged.py")
        (self.repo / "staged.py").write_text("x = 2\n")
        (self.repo / "untracked.md").write_text("# Hello\n")

        reply = {
            "type": "feat",
            "scope": "core",
            "subject": "Add initial project files (#99).",
            "body": "",
        }
        with MockOllamaServer([reply]) as server:
            res = self.run_cli(
                "--mode", "all", "--repo", str(self.repo), "--host", server.url
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(
                self.git("log", "-1", "--pretty=%s").strip(),
                "feat(core): add initial project files",
            )
            self.assertEqual(self.git("status", "--porcelain"), "")

    def test_grouped_mode_splits_files_including_spaces_quotes_intent_to_add_and_deletes(
        self,
    ) -> None:
        (self.repo / "old.txt").write_text("legacy\n")
        self.git("add", "old.txt")
        self.git("commit", "-qm", "chore: initial commit")

        (self.repo / "old.txt").unlink()
        (self.repo / "file with 'quotes' and space.py").write_text("print('ok')\n")
        (self.repo / "intent.nix").write_text("{ }: { }\n")
        self.git("add", "-N", "intent.nix")
        (self.repo / "README.md").write_text("# Docs\n")

        grouped_reply = {
            "commits": [
                {
                    "files": ["file with 'quotes' and space.py", "intent.nix"],
                    "type": "feat",
                    "scope": "nix",
                    "subject": "add python helper and nix module",
                    "body": "",
                },
                {
                    "files": ["old.txt", "README.md"],
                    "type": "docs",
                    "scope": "",
                    "subject": "replace legacy file with readme",
                    "body": "",
                },
            ]
        }
        with MockOllamaServer([grouped_reply]) as server:
            res = self.run_cli(
                "--mode", "grouped", "--repo", str(self.repo), "--host", server.url
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(self.git("status", "--porcelain"), "")
            subjects = self.git("log", "-2", "--pretty=%s").strip().splitlines()
            self.assertEqual(
                subjects,
                [
                    "docs: replace legacy file with readme",
                    "feat(nix): add python helper and nix module",
                ],
            )
            first_files = set(
                self.git("show", "--pretty=", "--name-only", "HEAD~1").strip().splitlines()
            )
            second_files = set(
                self.git("show", "--pretty=", "--name-only", "HEAD").strip().splitlines()
            )
            self.assertEqual(
                first_files, {"file with 'quotes' and space.py", "intent.nix"}
            )
            self.assertEqual(second_files, {"old.txt", "README.md"})

    def test_grouped_mode_recovers_omitted_files_and_strips_hallucinated_paths(self) -> None:
        (self.repo / "a.py").write_text("a = 1\n")
        (self.repo / "b.md").write_text("# Doc\n")

        first_reply = {
            "commits": [
                {
                    "files": ["a.py", "nonexistent.py"],
                    "type": "feat",
                    "scope": "",
                    "subject": "add module a",
                    "body": "",
                }
            ]
        }
        recovery_reply = {
            "type": "docs",
            "scope": "",
            "subject": "add documentation",
            "body": "",
        }
        with MockOllamaServer([first_reply, recovery_reply]) as server:
            res = self.run_cli(
                "--mode", "grouped", "--repo", str(self.repo), "--host", server.url
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(len(server.requests), 2)
            self.assertEqual(self.git("status", "--porcelain"), "")
            subjects = self.git("log", "-2", "--pretty=%s").strip().splitlines()
            self.assertEqual(subjects, ["docs: add documentation", "feat: add module a"])

    def test_grouped_mode_rejects_staged_changes(self) -> None:
        (self.repo / "staged.txt").write_text("staged\n")
        self.git("add", "staged.txt")
        with MockOllamaServer([]) as server:
            res = self.run_cli(
                "--mode", "grouped", "--repo", str(self.repo), "--host", server.url
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("staged changes", res.stderr)
            self.assertEqual(server.requests, [])

    def test_dry_run_does_not_mutate_git_state(self) -> None:
        (self.repo / "a.py").write_text("a = 1\n")
        (self.repo / "b.md").write_text("doc\n")
        reply = {
            "commits": [
                {
                    "files": ["a.py"],
                    "type": "feat",
                    "scope": "",
                    "subject": "add a",
                    "body": "",
                },
                {
                    "files": ["b.md"],
                    "type": "docs",
                    "scope": "",
                    "subject": "add b",
                    "body": "",
                },
            ]
        }
        with MockOllamaServer([reply]) as server:
            res = self.run_cli(
                "--mode",
                "grouped",
                "--repo",
                str(self.repo),
                "--host",
                server.url,
                "--dry-run",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("[dry-run]", res.stdout)
            self.assertIn("?? a.py", self.git("status", "--porcelain"))
            self.assertIn("?? b.md", self.git("status", "--porcelain"))

    def test_source_file_mentioning_binary_files_marker_is_not_treated_as_binary(
        self,
    ) -> None:
        (self.repo / "detector.py").write_text(
            'def check(s):\n    return "Binary files " in s and " differ" in s\n'
        )
        self.git("add", "-N", "detector.py")
        reply = {
            "type": "feat",
            "scope": "",
            "subject": "add binary diff detector",
            "body": "",
        }
        with MockOllamaServer([reply]) as server:
            res = self.run_cli(
                "--mode",
                "all",
                "--repo",
                str(self.repo),
                "--host",
                server.url,
                "--dry-run",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            user_msg = server.requests[0]["messages"][1]["content"]
            self.assertNotIn("(binary)", user_msg)
            self.assertIn("def check(s):", user_msg)

    def test_ollama_request_uses_json_format_bounded_ctx_and_predict_guardrails(
        self,
    ) -> None:
        (self.repo / "a.py").write_text("a = 1\n")
        (self.repo / "b.md").write_text("# Doc\n")
        reply = {
            "commits": [
                {
                    "files": ["a.py"],
                    "type": "feat",
                    "scope": "",
                    "subject": "add a",
                    "body": "",
                },
                {
                    "files": ["b.md"],
                    "type": "docs",
                    "scope": "",
                    "subject": "add b",
                    "body": "",
                },
            ]
        }
        with MockOllamaServer([reply]) as server:
            res = self.run_cli(
                "--mode",
                "grouped",
                "--repo",
                str(self.repo),
                "--host",
                server.url,
                "--dry-run",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(len(server.requests), 1)
            req = server.requests[0]
            self.assertEqual(req["format"], "json")
            self.assertEqual(req["options"]["num_ctx"], 6144)
            self.assertEqual(req["options"]["num_predict"], 1024)
            self.assertEqual(req["options"]["repeat_penalty"], 1.05)

    def test_format_changes_prompt_allocates_fair_budget_to_late_alphabetical_files(
        self,
    ) -> None:
        for i in range(1, 11):
            lines = [f"value_{i}_{j} = '{'x' * 22}'\n" for j in range(100)]
            (self.repo / f"a_{i:02d}.py").write_text("".join(lines))
        z_lines = [f"pad_{j} = '{'y' * 20}'\n" for j in range(9)]
        z_lines.append("UNIQUE_LATE_FILE_DIFF_MARKER = 42\n")
        z_lines.extend(["after_1 = 1\n", "after_2 = 2\n"])
        (self.repo / "z_tail.py").write_text("".join(z_lines))

        reply = {
            "type": "feat",
            "scope": "",
            "subject": "add sample files",
            "body": "",
        }
        with MockOllamaServer([reply]) as server:
            res = self.run_cli(
                "--mode",
                "all",
                "--repo",
                str(self.repo),
                "--host",
                server.url,
                "--dry-run",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            user_msg = server.requests[0]["messages"][1]["content"]
            self.assertLessEqual(len(user_msg), 14000)
            self.assertIn("UNIQUE_LATE_FILE_DIFF_MARKER = 42", user_msg)

    def test_context_overflow_400_retries_with_larger_num_ctx(self) -> None:
        (self.repo / "main.py").write_text("print('hi')\n")
        overflow_err = (
            400,
            {
                "error": (
                    "request (6200 tokens) exceeds the available context size "
                    "(6144 tokens)"
                )
            },
        )
        reply = {
            "type": "feat",
            "scope": "",
            "subject": "add main entry point",
            "body": "",
        }
        with MockOllamaServer([overflow_err, reply]) as server:
            res = self.run_cli(
                "--mode",
                "all",
                "--repo",
                str(self.repo),
                "--host",
                server.url,
                "--dry-run",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(len(server.requests), 2)
            self.assertEqual(server.requests[0]["options"]["num_ctx"], 6144)
            self.assertEqual(server.requests[1]["options"]["num_ctx"], 12288)


if __name__ == "__main__":
    unittest.main()
