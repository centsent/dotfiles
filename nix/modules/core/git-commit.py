#!/usr/bin/env python3
"""Local Ollama-backed Conventional Commit generator for `aic` and `aim`."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

COMMIT_TYPES: list[str] = [
    "feat",
    "fix",
    "refactor",
    "perf",
    "docs",
    "test",
    "ci",
    "build",
    "chore",
    "style",
]

DEFAULT_MODEL = "dotfiles-git-commit:latest"
DEFAULT_HOST = "http://127.0.0.1:11434"
DEFAULT_KEEP_ALIVE = "3m"
DEFAULT_NUM_CTX = 6144
DEFAULT_NUM_PREDICT = 1024
DEFAULT_REPEAT_PENALTY = 1.05
DEFAULT_TIMEOUT = 120
MAX_TOTAL_PROMPT_CHARS = 13500
MAX_FILE_DIFF_LINES = 90
MAX_FILE_DIFF_CHARS = 3000
MAX_LOCKFILE_DIFF_LINES = 20

LOCKFILE_PATTERNS = (
    re.compile(r"(^|/)flake\.lock$"),
    re.compile(r"(^|/).*-lock\.json$"),
    re.compile(r"(^|/)package-lock\.json$"),
    re.compile(r"(^|/)pnpm-lock\.yaml$"),
    re.compile(r"(^|/)yarn\.lock$"),
    re.compile(r"(^|/)Cargo\.lock$"),
    re.compile(r"(^|/)uv\.lock$"),
    re.compile(r"(^|/)poetry\.lock$"),
    re.compile(r"(^|/)go\.sum$"),
    re.compile(r"(^|/)requirements[^/]*\.txt$"),
    re.compile(r"\.min\.(js|css)$"),
)

SYSTEM_PROMPT_ALL = (
    "You generate concise Conventional Commit messages from Git repository changes.\n"
    "Respond ONLY with a valid JSON object matching the requested schema:\n"
    '- "type": one of "feat", "fix", "refactor", "perf", "docs", "test", "ci", "build", "chore", "style"\n'
    '- "scope": optional short lowercase component/module name (empty string "" if broad or root-level)\n'
    '- "subject": concise imperative lowercase summary (<= 68 chars, no trailing period, no PR numbers)\n'
    '- "body": optional newline-separated "- " bullet points only when multiple distinct changes need explanation; otherwise ""'
)

SYSTEM_PROMPT_GROUPED = (
    "You partition uncommitted Git repository changes into logical, atomic Conventional Commits based on functionality.\n"
    "Respond ONLY with a valid JSON object matching the requested schema:\n"
    '- "commits": ordered array of atomic commits.\n'
    "  Each item has:\n"
    '  - "files": non-empty array of exact repository-relative file paths belonging to this commit\n'
    '  - "type": one of "feat", "fix", "refactor", "perf", "docs", "test", "ci", "build", "chore", "style"\n'
    '  - "scope": optional short lowercase component/module name ("" if broad)\n'
    '  - "subject": concise imperative lowercase summary (<= 68 chars, no trailing period, no PR numbers)\n'
    '  - "body": optional "- " bullet list only when needed; otherwise ""\n'
    "Rules:\n"
    '1. Every changed file path in the input MUST appear in exactly one commit\'s "files" list (no omissions, no duplicates, no invented paths).\n'
    "2. Keep cohesive changes together (e.g. a feature/fix and its corresponding unit test or config template belong in the same commit).\n"
    "3. Separate unrelated concerns (e.g. independent roles/modules, CI workflows, documentation, or unrelated fixes) into distinct commits, ordered logically."
)

_PREFIX_RE = re.compile(
    r"^(feat|fix|refactor|perf|docs|test|ci|build|chore|style)(?:\([^)]*\))?:\s*",
    re.IGNORECASE,
)
_PR_SUFFIX_RE = re.compile(r"\s*\(#\d+\)\s*$")
_TRAILER_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(co-authored-by|signed-off-by|reviewed-by|acked-by|ai-assisted|generated with)\s*[:—-]",
    re.IGNORECASE,
)
_BINARY_DIFF_RE = re.compile(r"^Binary files .+ differ$", re.MULTILINE)


def is_lockfile_or_generated(path: str) -> bool:
    return any(pattern.search(path) for pattern in LOCKFILE_PATTERNS)


def count_diff_stats(diff_text: str) -> tuple[int, int]:
    added = 0
    deleted = 0
    for line in diff_text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            deleted += 1
    return added, deleted


def truncate_diff(path: str, diff_text: str) -> str:
    if not diff_text:
        return ""
    lines = diff_text.splitlines()
    if is_lockfile_or_generated(path):
        if len(lines) > MAX_LOCKFILE_DIFF_LINES:
            kept = lines[:MAX_LOCKFILE_DIFF_LINES]
            kept.append(
                f"[... lockfile/generated diff truncated ({len(lines) - MAX_LOCKFILE_DIFF_LINES} more lines) ...]"
            )
            return "\n".join(kept)
        return diff_text

    truncated = False
    if len(lines) > MAX_FILE_DIFF_LINES:
        lines = lines[:MAX_FILE_DIFF_LINES]
        truncated = True
    text = "\n".join(lines)
    if len(text) > MAX_FILE_DIFF_CHARS:
        text = text[:MAX_FILE_DIFF_CHARS].rstrip("\n")
        truncated = True
    if truncated:
        text += "\n[... diff truncated ...]"
    return text


def format_changes_prompt(
    file_entries: list[dict[str, Any]],
    hint: str = "",
    max_total_chars: int = MAX_TOTAL_PROMPT_CHARS,
) -> str:
    """Format file entries into the exact manifest + per-file diff prompt."""
    sorted_entries = sorted(file_entries, key=lambda item: item["path"])
    manifest_lines = [f"Changed files ({len(sorted_entries)}):"]
    for entry in sorted_entries:
        status = entry.get("status", "M")
        path = entry["path"]
        untracked = entry.get("untracked", False)
        is_binary = entry.get("binary", False)
        added = entry.get("added", 0)
        deleted = entry.get("deleted", 0)
        tag = f"[{status}]"
        if untracked and status == "A":
            tag = "[A] (untracked)"
        if is_binary:
            manifest_lines.append(f"- {tag} {path} (binary)")
        else:
            manifest_lines.append(f"- {tag} {path} (+{added} -{deleted})")

    manifest = "\n".join(manifest_lines)
    hint_block = f"\n\nAdditional user context: {hint.strip()}" if hint.strip() else ""
    if len(manifest) + len(hint_block) >= max_total_chars - 64:
        return (manifest + hint_block)[:max_total_chars]

    remaining_budget = max_total_chars - len(manifest) - len(hint_block) - 64

    raw_blocks: list[tuple[str, str]] = []
    for entry in sorted_entries:
        path = entry["path"]
        status = entry.get("status", "M")
        is_binary = entry.get("binary", False)
        header = f"### File: {path} [{status}]"
        if is_binary:
            block = f"{header}\n[binary file changed]"
        else:
            diff_body = truncate_diff(path, entry.get("diff", ""))
            block = f"{header}\n{diff_body}" if diff_body else header
        raw_blocks.append((header, block))

    patch_blocks: list[str] = []
    if sum(len(header) + 2 for header, _ in raw_blocks) > remaining_budget:
        used = 0
        for header, _ in raw_blocks:
            cost = len(header) + 2
            if used + cost > remaining_budget:
                break
            patch_blocks.append(header)
            used += cost
    else:
        lo, hi = 0, MAX_FILE_DIFF_CHARS + 256
        while lo < hi:
            mid = (lo + hi + 1) // 2
            total_cost = sum(
                min(len(block), max(len(header), mid)) + 2
                for header, block in raw_blocks
            )
            if total_cost <= remaining_budget:
                lo = mid
            else:
                hi = mid - 1
        cap = lo
        suffix = "\n[... diff truncated ...]"
        for header, block in raw_blocks:
            if len(block) > cap:
                if cap >= len(header) + len(suffix) + 16:
                    cut = cap - len(suffix)
                    block = block[:cut].rstrip("\n") + suffix
                else:
                    block = header
            patch_blocks.append(block)

    parts = [manifest]
    if patch_blocks:
        parts.append("\n\n".join(patch_blocks))
    result = "\n\n".join(parts)
    if hint_block:
        result += hint_block
    return result


def normalize_commit_message(commit_obj: dict[str, Any]) -> tuple[str, str]:
    """Normalize structured JSON fields into (header, body) Conventional Commit strings."""
    raw_type = str(commit_obj.get("type", "chore")).strip().lower()
    commit_type = raw_type if raw_type in COMMIT_TYPES else "chore"

    raw_scope = str(commit_obj.get("scope", "") or "").strip()
    raw_scope = raw_scope.strip("()[] ")
    scope = re.sub(r"[^a-z0-9_./-]", "", raw_scope.lower()).strip("/.-")

    raw_subject = str(commit_obj.get("subject", "") or "").strip()
    raw_subject = " ".join(raw_subject.splitlines()).strip()
    raw_subject = _PREFIX_RE.sub("", raw_subject).strip()
    raw_subject = raw_subject.rstrip(".! ")
    raw_subject = _PR_SUFFIX_RE.sub("", raw_subject).strip()
    raw_subject = raw_subject.rstrip(".! ")
    raw_subject = re.sub(r"\s+", " ", raw_subject)

    if raw_subject:
        first_word = raw_subject.split(" ", 1)[0]
        if re.fullmatch(r"[A-Z][a-z]+", first_word):
            raw_subject = raw_subject[0].lower() + raw_subject[1:]
    else:
        raw_subject = "update files"

    prefix = f"{commit_type}({scope}): " if scope else f"{commit_type}: "
    max_subject_len = max(16, 72 - len(prefix))
    if len(raw_subject) > max_subject_len:
        trimmed = raw_subject[:max_subject_len].rsplit(" ", 1)[0].rstrip(" ,;:-")
        raw_subject = trimmed if len(trimmed) >= 12 else raw_subject[:max_subject_len].rstrip()
    header = f"{prefix}{raw_subject}"

    raw_body = str(commit_obj.get("body", "") or "").strip()
    cleaned_lines = [
        line.rstrip()
        for line in raw_body.splitlines()
        if not _TRAILER_LINE_RE.match(line)
    ]
    body = "\n".join(cleaned_lines).strip()
    if body.lower() == raw_subject.lower() or body.lower() == header.lower():
        body = ""
    return header, body


def normalize_host_url(raw_host: str) -> str:
    host = raw_host.strip()
    if not host:
        return DEFAULT_HOST
    if not host.startswith(("http://", "https://")):
        host = f"http://{host}"
    return host.rstrip("/")


def is_local_default_ollama(host: str) -> bool:
    parsed = urllib.parse.urlparse(host)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return parsed.hostname in ("127.0.0.1", "localhost", "::1") and port == 11434


def probe_ollama(host: str, timeout: float = 2.0) -> bool:
    url = f"{host}/api/version"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def ensure_ollama_ready(host: str) -> None:
    if probe_ollama(host):
        return
    if is_local_default_ollama(host):
        ollama_bin = shutil.which("ollama")
        if ollama_bin:
            env = os.environ.copy()
            env.update(
                {
                    "OLLAMA_HOST": "127.0.0.1:11434",
                    "OLLAMA_KEEP_ALIVE": DEFAULT_KEEP_ALIVE,
                    "OLLAMA_MAX_LOADED_MODELS": "1",
                    "OLLAMA_NUM_PARALLEL": "1",
                    "OLLAMA_CONTEXT_LENGTH": str(DEFAULT_NUM_CTX),
                    "OLLAMA_FLASH_ATTENTION": "1",
                    "OLLAMA_KV_CACHE_TYPE": "q8_0",
                    "OLLAMA_NO_CLOUD": "1",
                }
            )
            subprocess.Popen(
                [ollama_bin, "serve"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if probe_ollama(host, timeout=1.0):
                    return
                time.sleep(0.25)
    raise RuntimeError(
        f"Cannot reach Ollama server at {host}. "
        "Start it with `systemctl --user start ollama.service` or `ollama serve`."
    )


def call_ollama_json(
    host: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    *,
    expect_grouped: bool = False,
    keep_alive: str = DEFAULT_KEEP_ALIVE,
    num_ctx: int = DEFAULT_NUM_CTX,
) -> dict[str, Any]:
    ensure_ollama_ready(host)
    current_num_ctx = num_ctx
    body = ""
    for attempt in range(2):
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "format": "json",
            "stream": False,
            "keep_alive": keep_alive,
            "options": {
                "temperature": 0.1,
                "top_p": 0.9,
                "num_ctx": current_num_ctx,
                "num_predict": DEFAULT_NUM_PREDICT,
                "repeat_penalty": DEFAULT_REPEAT_PENALTY,
            },
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{host}/api/chat",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
                body = resp.read().decode("utf-8")
            break
        except urllib.error.HTTPError as exc:
            err_detail = exc.read().decode("utf-8", errors="replace").strip()
            if (
                attempt == 0
                and exc.code == 400
                and "context" in err_detail.lower()
                and current_num_ctx < 16384
            ):
                current_num_ctx = min(16384, current_num_ctx * 2)
                continue
            if exc.code == 404:
                raise RuntimeError(
                    f"Ollama model '{model}' not found at {host}. "
                    f"Create or pull it first (server response: {err_detail})."
                ) from exc
            raise RuntimeError(
                f"Ollama request failed with HTTP {exc.code}: {err_detail}"
            ) from exc
        except TimeoutError as exc:
            raise RuntimeError(
                f"Ollama request timed out after {DEFAULT_TIMEOUT}s at {host}."
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Ollama connection failed at {host}: {exc}") from exc

    parsed = json.loads(body)
    content = parsed.get("message", {}).get("content", "").strip()
    if not content:
        raise RuntimeError("Ollama returned an empty response.")
    # Strip accidental markdown code fences if a custom server ignored format.
    if content.startswith("```"):
        content = re.sub(r"^```[a-zA-Z0-9_-]*\n?", "", content)
        content = re.sub(r"\n?```$", "", content).strip()
    try:
        parsed_obj = json.loads(content)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Model returned invalid JSON: {content[:300]}") from exc
    if expect_grouped and isinstance(parsed_obj, list):
        return {"commits": parsed_obj}
    if not isinstance(parsed_obj, dict):
        raise RuntimeError(f"Model returned non-object JSON: {content[:300]}")
    return parsed_obj


def run_git(
    repo: Path,
    args: list[str],
    *,
    check: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        text=text,
        capture_output=True,
    )


def has_staged_changes(repo: Path) -> bool:
    res = run_git(repo, ["diff", "--cached", "--quiet", "--"], check=False)
    return res.returncode != 0


def parse_status_z(raw_bytes: bytes) -> list[dict[str, str]]:
    """Parse `git status --porcelain=v1 -z --untracked-files=all`."""
    if not raw_bytes:
        return []
    tokens = raw_bytes.split(b"\x00")
    records: list[dict[str, str]] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        entry = tok.decode("utf-8", errors="surrogateescape")
        if len(entry) < 4:
            i += 1
            continue
        xy = entry[:2]
        path = entry[3:]
        orig_path = ""
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i + 1 < len(tokens):
                orig_path = tokens[i + 1].decode("utf-8", errors="surrogateescape")
            i += 2
        else:
            i += 1
        records.append({"xy": xy, "path": path, "orig_path": orig_path})
    return records


def build_untracked_diff(repo: Path, rel_path: str) -> tuple[str, bool, int, int]:
    full_path = repo / rel_path
    if full_path.is_symlink():
        target = os.readlink(full_path)
        diff = (
            f"diff --git a/{rel_path} b/{rel_path}\n"
            "new file mode 120000\n"
            "--- /dev/null\n"
            f"+++ b/{rel_path}\n"
            "@@ -0,0 +1 @@\n"
            f"+{target}"
        )
        return diff, False, 1, 0
    try:
        raw = full_path.read_bytes()
    except OSError:
        return "", True, 0, 0
    if b"\x00" in raw[:8192]:
        return "", True, 0, 0
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if not lines:
        diff = (
            f"diff --git a/{rel_path} b/{rel_path}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{rel_path}"
        )
        return diff, False, 0, 0
    added_lines = [f"+{line}" for line in lines[: MAX_FILE_DIFF_LINES + 5]]
    diff = (
        f"diff --git a/{rel_path} b/{rel_path}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{rel_path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        + "\n".join(added_lines)
    )
    return diff, False, len(lines), 0


def collect_staged_entries(repo: Path) -> list[dict[str, Any]]:
    status_proc = run_git(
        repo,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        text=False,
    )
    records = parse_status_z(status_proc.stdout)
    entries: list[dict[str, Any]] = []
    for rec in records:
        x = rec["xy"][0]
        if x in (" ", "?"):
            continue
        path = rec["path"]
        orig_path = rec["orig_path"]
        diff_args = ["diff", "--cached", "--unified=3", "--"]
        if orig_path:
            diff_args.extend([orig_path, path])
        else:
            diff_args.append(path)
        diff_proc = run_git(repo, diff_args, check=False, text=False)
        diff_text = diff_proc.stdout.decode("utf-8", errors="replace")
        is_binary = bool(_BINARY_DIFF_RE.search(diff_text))
        added, deleted = (0, 0) if is_binary else count_diff_stats(diff_text)
        status_code = "R" if x in ("R", "C") else x
        entries.append(
            {
                "path": path,
                "orig_path": orig_path,
                "status": status_code,
                "untracked": False,
                "binary": is_binary,
                "added": added,
                "deleted": deleted,
                "diff": diff_text,
            }
        )
    return entries


def collect_working_tree_entries(
    repo: Path, *, include_staged: bool = False
) -> list[dict[str, Any]]:
    status_proc = run_git(
        repo,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        text=False,
    )
    records = parse_status_z(status_proc.stdout)
    entries: list[dict[str, Any]] = []
    for rec in records:
        xy = rec["xy"]
        x, y = xy[0], xy[1]
        path = rec["path"]
        orig_path = rec["orig_path"]

        if xy == "??":
            diff_text, is_binary, added, deleted = build_untracked_diff(repo, path)
            entries.append(
                {
                    "path": path,
                    "orig_path": "",
                    "status": "A",
                    "untracked": True,
                    "binary": is_binary,
                    "added": added,
                    "deleted": deleted,
                    "diff": diff_text,
                }
            )
            continue

        diffs: list[str] = []
        if include_staged and x not in (" ", "?"):
            staged_args = ["diff", "--cached", "--unified=3", "--"]
            if orig_path:
                staged_args.extend([orig_path, path])
            else:
                staged_args.append(path)
            staged_out = run_git(repo, staged_args, check=False, text=False).stdout
            decoded = staged_out.decode("utf-8", errors="replace").strip()
            if decoded:
                diffs.append(decoded)

        if y != " " or not include_staged:
            wt_out = run_git(
                repo, ["diff", "--unified=3", "--", path], check=False, text=False
            ).stdout
            decoded = wt_out.decode("utf-8", errors="replace").strip()
            if decoded:
                diffs.append(decoded)

        diff_text = "\n".join(diffs)
        is_binary = bool(_BINARY_DIFF_RE.search(diff_text))
        added, deleted = (0, 0) if is_binary else count_diff_stats(diff_text)

        if y == "A" or x == "A":
            status_code = "A"
        elif y == "D" or x == "D":
            status_code = "D"
        elif x in ("R", "C") or y in ("R", "C"):
            status_code = "R"
        else:
            status_code = "M"

        entries.append(
            {
                "path": path,
                "orig_path": orig_path,
                "status": status_code,
                "untracked": False,
                "binary": is_binary,
                "added": added,
                "deleted": deleted,
                "diff": diff_text,
            }
        )
    return entries


def git_commit_message(repo: Path, header: str, body: str) -> int:
    cmd = ["git", "-C", str(repo), "commit", "-m", header]
    if body:
        cmd.extend(["-m", body])
    proc = subprocess.run(cmd)
    return proc.returncode


def sanitize_groups(
    raw_commits: list[dict[str, Any]],
    valid_paths: set[str],
    assigned: set[str],
) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in raw_commits:
        raw_files = item.get("files", [])
        if not isinstance(raw_files, list):
            continue
        group_files: list[str] = []
        for candidate in raw_files:
            if not isinstance(candidate, str):
                continue
            path = candidate.strip()
            if path in valid_paths and path not in assigned:
                assigned.add(path)
                group_files.append(path)
        if group_files:
            cleaned.append(
                {
                    "files": group_files,
                    "type": item.get("type", "chore"),
                    "scope": item.get("scope", ""),
                    "subject": item.get("subject", ""),
                    "body": item.get("body", ""),
                }
            )
    return cleaned


def run_mode_all(
    repo: Path,
    host: str,
    model: str,
    keep_alive: str,
    hint: str,
    dry_run: bool,
) -> int:
    status_proc = run_git(
        repo,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        text=False,
    )
    if not status_proc.stdout:
        print("Nothing to commit.", file=sys.stderr)
        return 0

    if dry_run:
        entries = collect_working_tree_entries(repo, include_staged=True)
    else:
        run_git(repo, ["add", "-A"])
        if not has_staged_changes(repo):
            print("Nothing to commit.", file=sys.stderr)
            return 0
        entries = collect_staged_entries(repo)

    if not entries:
        print("Nothing to commit.", file=sys.stderr)
        return 0

    user_prompt = format_changes_prompt(entries, hint=hint)
    result = call_ollama_json(
        host=host,
        model=model,
        system_prompt=SYSTEM_PROMPT_ALL,
        user_prompt=user_prompt,
        expect_grouped=False,
        keep_alive=keep_alive,
    )
    header, body = normalize_commit_message(result)

    if dry_run:
        print(f"[dry-run] {header}")
        if body:
            print(body)
        print(f"[dry-run] files ({len(entries)}): {', '.join(e['path'] for e in entries)}")
        return 0

    print(f"aic: {header}")
    return git_commit_message(repo, header, body)


def plan_grouped_commits(
    entries: list[dict[str, Any]],
    host: str,
    model: str,
    keep_alive: str,
    hint: str,
) -> list[dict[str, Any]]:
    by_path = {e["path"]: e for e in entries}
    valid_paths = set(by_path.keys())
    assigned: set[str] = set()
    planned: list[dict[str, Any]] = []

    if len(entries) == 1:
        single = call_ollama_json(
            host=host,
            model=model,
            system_prompt=SYSTEM_PROMPT_ALL,
            user_prompt=format_changes_prompt(entries, hint=hint),
            expect_grouped=False,
            keep_alive=keep_alive,
        )
        return [
            {
                "files": [entries[0]["path"]],
                "type": single.get("type", "chore"),
                "scope": single.get("scope", ""),
                "subject": single.get("subject", ""),
                "body": single.get("body", ""),
            }
        ]

    first_resp = call_ollama_json(
        host=host,
        model=model,
        system_prompt=SYSTEM_PROMPT_GROUPED,
        user_prompt=format_changes_prompt(entries, hint=hint),
        expect_grouped=True,
        keep_alive=keep_alive,
    )
    planned.extend(sanitize_groups(first_resp.get("commits", []), valid_paths, assigned))

    # Pass 2: recover any files omitted by the model.
    remaining_paths = sorted(valid_paths - assigned)
    if remaining_paths:
        rem_entries = [by_path[p] for p in remaining_paths]
        top_dirs = {p.split("/", 1)[0] if "/" in p else "" for p in remaining_paths}
        if len(rem_entries) <= 3 and len(top_dirs) == 1:
            single = call_ollama_json(
                host=host,
                model=model,
                system_prompt=SYSTEM_PROMPT_ALL,
                user_prompt=format_changes_prompt(rem_entries, hint=hint),
                expect_grouped=False,
                keep_alive=keep_alive,
            )
            planned.append(
                {
                    "files": remaining_paths,
                    "type": single.get("type", "chore"),
                    "scope": single.get("scope", ""),
                    "subject": single.get("subject", ""),
                    "body": single.get("body", ""),
                }
            )
            assigned.update(remaining_paths)
        else:
            second_resp = call_ollama_json(
                host=host,
                model=model,
                system_prompt=SYSTEM_PROMPT_GROUPED,
                user_prompt=format_changes_prompt(rem_entries, hint=hint),
                expect_grouped=True,
                keep_alive=keep_alive,
            )
            planned.extend(
                sanitize_groups(second_resp.get("commits", []), valid_paths, assigned)
            )

    # Final fallback guarantee: 100% file coverage.
    still_remaining = sorted(valid_paths - assigned)
    if still_remaining:
        rem_entries = [by_path[p] for p in still_remaining]
        single = call_ollama_json(
            host=host,
            model=model,
            system_prompt=SYSTEM_PROMPT_ALL,
            user_prompt=format_changes_prompt(rem_entries, hint=hint),
            expect_grouped=False,
            keep_alive=keep_alive,
        )
        planned.append(
            {
                "files": still_remaining,
                "type": single.get("type", "chore"),
                "scope": single.get("scope", ""),
                "subject": single.get("subject", ""),
                "body": single.get("body", ""),
            }
        )

    return planned


def run_mode_grouped(
    repo: Path,
    host: str,
    model: str,
    keep_alive: str,
    hint: str,
    dry_run: bool,
) -> int:
    if has_staged_changes(repo):
        print(
            "aim: commit or unstage existing staged changes before grouping commits.",
            file=sys.stderr,
        )
        return 1

    entries = collect_working_tree_entries(repo, include_staged=False)
    if not entries:
        print("Nothing to commit.", file=sys.stderr)
        return 0

    by_path = {e["path"]: e for e in entries}
    planned = plan_grouped_commits(entries, host, model, keep_alive, hint)

    if dry_run:
        for idx, group in enumerate(planned, start=1):
            header, body = normalize_commit_message(group)
            print(f"[dry-run] ({idx}/{len(planned)}) {header}")
            if body:
                print(body)
            print(f"  files: {', '.join(group['files'])}")
        return 0

    for idx, group in enumerate(planned, start=1):
        if has_staged_changes(repo):
            print(
                "aim: refusing to continue because index is not empty before next commit.",
                file=sys.stderr,
            )
            return 1

        group_files = group["files"]
        allowed_staged = set(group_files)
        add_paths = list(group_files)
        for path in group_files:
            orig = by_path.get(path, {}).get("orig_path", "")
            if orig:
                allowed_staged.add(orig)
                add_paths.append(orig)

        run_git(repo, ["add", "-A", "--", *add_paths])

        staged_names_proc = run_git(
            repo, ["diff", "--cached", "--name-only", "-z"], text=False
        )
        staged_names = [
            tok.decode("utf-8", errors="surrogateescape")
            for tok in staged_names_proc.stdout.split(b"\x00")
            if tok
        ]
        if not staged_names:
            continue

        unexpected = [p for p in staged_names if p not in allowed_staged]
        if unexpected:
            print(
                f"aim: unexpected files staged for group {idx}: {', '.join(unexpected)}",
                file=sys.stderr,
            )
            return 1

        header, body = normalize_commit_message(group)
        print(f"aim ({idx}/{len(planned)}): {header}")
        rc = git_commit_message(repo, header, body)
        if rc != 0:
            return rc

    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="dotfiles-git-commit",
        description="Generate and create Conventional Commits using a local Ollama model.",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "grouped"),
        required=True,
        help="Commit mode: 'all' (aic) creates one commit; 'grouped' (aim) splits into atomic commits.",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Path to the Git repository root (defaults to git rev-parse --show-toplevel).",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("DOTFILES_GIT_COMMIT_MODEL", DEFAULT_MODEL),
        help=f"Ollama model name (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--host",
        default=(
            os.environ.get("DOTFILES_GIT_COMMIT_HOST")
            or os.environ.get("OLLAMA_HOST")
            or DEFAULT_HOST
        ),
        help=f"Ollama base URL (default: {DEFAULT_HOST}).",
    )
    parser.add_argument(
        "--keep-alive",
        default=os.environ.get("DOTFILES_GIT_COMMIT_KEEP_ALIVE", DEFAULT_KEEP_ALIVE),
        help=f"Ollama keep_alive duration (default: {DEFAULT_KEEP_ALIVE}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned commit(s) without staging or committing changes.",
    )
    parser.add_argument(
        "--hint",
        default="",
        help="Optional extra context for the commit message model.",
    )
    parser.add_argument(
        "extra_hint",
        nargs="*",
        help="Optional positional context appended to --hint.",
    )
    return parser.parse_args(argv)


def resolve_repo_root(repo_arg: str | None) -> Path:
    if repo_arg:
        root = Path(repo_arg).resolve()
        proc = run_git(root, ["rev-parse", "--show-toplevel"], check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"Not a Git repository: {repo_arg}")
        return Path(proc.stdout.strip()).resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        check=False,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "Not inside a Git repository.")
    return Path(proc.stdout.strip()).resolve()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    hint_parts = [p for p in [args.hint, " ".join(args.extra_hint)] if p.strip()]
    hint = " ".join(hint_parts)
    host = normalize_host_url(args.host)

    try:
        repo = resolve_repo_root(args.repo)
        if args.mode == "all":
            return run_mode_all(
                repo=repo,
                host=host,
                model=args.model,
                keep_alive=args.keep_alive,
                hint=hint,
                dry_run=args.dry_run,
            )
        return run_mode_grouped(
            repo=repo,
            host=host,
            model=args.model,
            keep_alive=args.keep_alive,
            hint=hint,
            dry_run=args.dry_run,
        )
    except RuntimeError as exc:
        print(f"dotfiles-git-commit: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        if exc.stderr:
            print(exc.stderr.strip(), file=sys.stderr)
        return exc.returncode or 1


if __name__ == "__main__":
    raise SystemExit(main())
