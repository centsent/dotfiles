#!/usr/bin/env python3
"""Telegram daily assistant & sandbox task dispatcher with RTX 3070 faster-whisper."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, time as dt_time
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger("ai-assistant")

# Optional compile-time whitelist fallback; runtime TELEGRAM_USER_ID / TELEGRAM_ALLOWED_USER_IDS
# is also required so unauthorized users are strictly blocked before any action executes.
HARDCODED_ALLOWED_USER_IDS: frozenset[int] = frozenset()

SUPPORTED_AGENTS: tuple[str, ...] = ("claude", "claude-fable", "agy", "gemini", "codex", "http")
CODING_AGENTS: tuple[str, ...] = ("claude", "claude-fable", "agy", "gemini", "codex")
FABLE_AGENT_ALIASES: tuple[str, ...] = (
    "claude-fable",
    "claude-fabel",
    "claudefable",
    "claudefabel",
    "claude_fable",
    "claude_fabel",
    "fable",
)
FAILOVER_CHAINS: dict[str, tuple[str, ...]] = {
    "claude": ("claude", "agy", "codex"),
    "claude-fable": ("claude-fable", "claude", "agy", "codex"),
}
QUOTA_PROVIDER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
MACHINE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
USAGE_PERIODS: tuple[str, ...] = ("today", "7d", "30d", "all")
REMOTE_PATH_EXPORT = (
    'export PATH="$HOME/.local/bin:$HOME/.bun/bin:$HOME/.nix-profile/bin:'
    '$HOME/.local/share/mise/shims:$HOME/.cargo/bin:/usr/local/bin:/opt/homebrew/bin:'
    '/usr/bin:/bin:/usr/sbin:/sbin:$PATH"'
)

BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("menu", "Open interactive control panel"),
    ("quota", "Check Claude / Codex / Antigravity quotas"),
    ("usage", "Show today and 7-day token usage"),
    ("agent", "Show or switch default Q&A agent"),
    ("claude", "Ask Claude Opus 5.5 (or set as default)"),
    ("fable", "Ask Claude Fable 5.2 (explicit high-tier mode)"),
    ("agy", "Ask official Antigravity CLI (or set as default)"),
    ("gemini", "Ask Gemini (or set as default without args)"),
    ("codex", "Ask Codex (or set as default without args)"),
    ("task", "Dispatch sandbox task (/task [@machine] repo prompt)"),
    ("tasks", "List active AI worktrees and Herdr terminals"),
    ("peek", "Inspect latest terminal screen (/peek task_id)"),
    ("send", "Send follow-up message to terminal (/send id msg)"),
    ("diff", "Show git changes for a task (/diff task_id)"),
    ("clean", "Clean up sandbox task and worktree (/clean id)"),
    ("machines", "List connected Herdr machines and status"),
    ("status", "Show Magpie, Herdr, and GPU status"),
    ("briefing", "Generate today's calendar and email briefing"),
    ("help", "Show all commands and voice usage"),
)

AGENT_DEFAULT_HTTP_MODELS: dict[str, str] = {
    "claude": "group/coding-main",
    "claude-fable": "group/claude-fable",
    "gemini": "group/deep-context",
    "codex": "group/second-opinion",
    "http": "group/coding-main",
}
DEFAULT_WORKTREE_ROOT = Path("/tmp/ai-worktrees")

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_AGENT_TOKEN_PATTERN = (
    r"claude-fable|claude-fabel|claudefable|claudefabel|claude_fable|claude_fabel|fable|"
    r"claude|agy|gemini|codex"
)
AGENT_PREFIX_RE = re.compile(
    rf"^\s*(?:@|(?:ask|use|hey|with)\s+)({_AGENT_TOKEN_PATTERN})\b[\s:,-]*(.+)$",
    re.IGNORECASE | re.DOTALL,
)
COLON_AGENT_PREFIX_RE = re.compile(
    rf"^\s*({_AGENT_TOKEN_PATTERN})\s*:\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)
VOICE_TASK_INTENT_RE = re.compile(
    r"^\s*(?:dispatch|sandbox\s+task|coding\s+task|start\s+task|task)\s+"
    r"(?:(?:on\s+|@)([A-Za-z0-9._-]+)\s+)?"
    r"([A-Za-z0-9._/-]+)"
    rf"(?:\s+(?:(?:with|using|via|on)\s+)?({_AGENT_TOKEN_PATTERN})\b)?[\s:,-]+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
QUOTA_ERROR_RE = re.compile(
    r"(?:\b429\b|rate[\s_-]*limit|usage[\s_-]*limit|quota[\s_-]*(?:exceeded|exhausted|limit|reached)|"
    r"hit your(?: \w+)? limit|too many requests|credit balance|limit reached|overloaded|"
    r"exhausted your capacity|capacity limit|all (?:models|routes) (?:exhausted|resting|failed))",
    re.IGNORECASE,
)

HIGH_RISK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "git_push",
        re.compile(r"(?:\bgit\s+push\b|force\s+push|push\s+(?:to\s+remote|branch))", re.IGNORECASE),
    ),
    (
        "file_delete",
        re.compile(
            r"(?:(?<!\w)rm\s+-[a-zA-Z]*[rf]|(?<!\w)rm\s+\S+|\bunlink\b|\bshred\b|\brmdir\b|"
            r"\b(?:delete|remove|wipe)\s+(?:the\s+)?(?:file|folder|dir|directory)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "send_email",
        re.compile(
            r"(?:\bsend\s+(?:an?\s+)?e?mail\b|\bgmail\s+send\b|\breply\s+to\s+(?:the\s+)?e?mail\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "calendar_write",
        re.compile(
            r"\b(?:create|delete|cancel|update)\s+(?:a\s+|the\s+)?(?:calendar\s+)?(?:event|meeting)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_mutation",
        re.compile(
            r"(?:\bsudo\b|\bsystemctl\s+(?:restart|stop|start|disable|enable)\b|"
            r"\bemerge\b|\breboot\b|\bshutdown\b|\bpoweroff\b|\bkill\s+-9\b)",
            re.IGNORECASE,
        ),
    ),
)

READONLY_SYSTEM_PROMPT = (
    "You are a concise personal daily assistant running on the user's Gentoo workstation. "
    "Use read-only tools and MCP integrations (calendar, email lookup, notes, web summary). "
    "NEVER execute git push, delete files, send emails, or modify external state in read-only mode. "
    "Reply in English unless the user explicitly asks for another language."
)

CONFIRMED_SYSTEM_PROMPT = (
    "You are a personal assistant executing an action explicitly confirmed by the whitelisted owner "
    "via Telegram Inline Keyboard. Execute only the confirmed scope carefully and summarize the outcome concisely. "
    "Reply in English unless the user explicitly asks for another language."
)

DEFAULT_DAILY_BRIEFING_PROMPT = (
    "Summarize today's key calendar events and important unread emails in concise English bullet points."
)

SANDBOX_TASK_SUFFIX = (
    "\n\n[Sandbox Task Guardrails]\n"
    "- Work strictly inside this isolated git worktree branch.\n"
    "- Run relevant tests/checks after making changes.\n"
    "- Commit your verified changes locally (`git commit`), NEVER run `git push`.\n"
    "- End with a concise English summary of changes and test results."
)


def parse_allowed_user_ids(raw: str | None) -> frozenset[int]:
    ids: set[int] = set(HARDCODED_ALLOWED_USER_IDS)
    if raw:
        for token in re.split(r"[\s,;]+", raw.strip()):
            if not token:
                continue
            try:
                ids.add(int(token))
            except ValueError as exc:
                raise ValueError(f"Invalid Telegram user ID {token!r}") from exc
    return frozenset(ids)


def is_authorized_user(user_id: int | None, allowed_ids: Collection[int]) -> bool:
    if user_id is None or not allowed_ids:
        return False
    return user_id in allowed_ids


def classify_risk(text: str) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    for label, pattern in HIGH_RISK_RULES:
        if pattern.search(text):
            reasons.append(label)
    return (bool(reasons), reasons)


def normalize_agent_name(raw: str) -> str:
    cleaned = raw.strip().lower()
    if cleaned in FABLE_AGENT_ALIASES:
        return "claude-fable"
    return cleaned


def is_quota_limit_error(exc_or_text: BaseException | str) -> bool:
    return bool(QUOTA_ERROR_RE.search(str(exc_or_text)))


def _window_reset_passed(resets_at: str | None) -> bool:
    if not resets_at or not isinstance(resets_at, str):
        return False
    try:
        dt = datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return False
        return datetime.now(dt.tzinfo) >= dt
    except ValueError:
        return False


def _read_magpie_quota_snapshot(quotas_path: Path | None = None) -> dict[str, float]:
    path = quotas_path or Path(
        os.environ.get("MAGPIE_QUOTAS_FILE", str(Path.home() / ".config" / "magpie" / "quotas.json"))
    )
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}

    snapshot: dict[str, float] = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        provider = key.split("/", 1)[0].strip().lower()
        quota_obj = entry.get("quota")
        if not isinstance(quota_obj, dict):
            continue
        windows = quota_obj.get("windows")
        if not isinstance(windows, list):
            continue
        for win in windows:
            if not isinstance(win, dict):
                continue
            wname = str(win.get("name") or "").strip()
            wname_l = wname.lower()
            used_val = win.get("used")
            if not isinstance(used_val, (int, float)):
                continue
            used_f = 0.0 if _window_reset_passed(win.get("resetsAt")) else float(used_val)
            metric_key: str | None = None
            if provider == "claude":
                if "fable" in wname_l:
                    metric_key = "claude_fable_used"
                elif "5 hour" in wname_l or "5h" in wname_l:
                    metric_key = "claude_5h_used"
                elif ("7 day" in wname_l or "7d" in wname_l) and "·" not in wname:
                    metric_key = "claude_7d_used"
            elif provider == "codex":
                if "7 day" in wname_l or "7d" in wname_l:
                    metric_key = "codex_7d_used"
            if metric_key is not None:
                if metric_key not in snapshot or used_f < snapshot[metric_key]:
                    snapshot[metric_key] = used_f
    return snapshot


def _precheck_skip_reason(backend: str, snap: dict[str, float]) -> str | None:
    if backend == "claude-fable":
        if snap.get("claude_5h_used", 0.0) >= 100.0:
            return "Claude 5h quota exhausted"
        if snap.get("claude_7d_used", 0.0) >= 100.0:
            return "Claude 7d quota exhausted"
        if snap.get("claude_fable_used", 0.0) >= 100.0:
            return "Claude Fable 7d quota exhausted"
    elif backend == "claude":
        if snap.get("claude_5h_used", 0.0) >= 100.0:
            return "Claude 5h quota exhausted"
        if snap.get("claude_7d_used", 0.0) >= 100.0:
            return "Claude 7d quota exhausted"
    elif backend == "agy":
        if not shutil.which("agy"):
            return "agy CLI not found"
    return None


def parse_agent_prefix(text: str) -> tuple[str | None, str]:
    stripped = text.strip()
    if not stripped:
        return (None, "")
    for pattern in (AGENT_PREFIX_RE, COLON_AGENT_PREFIX_RE):
        match = pattern.match(stripped)
        if match:
            agent = normalize_agent_name(match.group(1))
            rest = match.group(2).strip()
            if rest:
                return (agent, rest)
    return (None, stripped)


def normalize_machine_name(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip().lstrip("@").lower()
    if not cleaned or cleaned in ("local", "hub", "desktop", "localhost"):
        return None
    if not MACHINE_NAME_RE.match(cleaned):
        raise ValueError(f"Invalid machine name: {raw!r}")
    return cleaned


@dataclass(frozen=True)
class SandboxTaskRequest:
    repo_name: str
    agent: str
    prompt: str
    machine: str | None = None


def parse_task_command_args(raw_args: str, default_agent: str = "claude") -> SandboxTaskRequest:
    text = raw_args.strip()
    if not text:
        raise ValueError(
            "Usage: /task [@machine] <repo> [claude|claude-fable|agy|gemini|codex] <task description>"
        )

    machine: str | None = None
    rest = text
    if text.startswith("@"):
        machine_parts = text.split(None, 1)
        machine = normalize_machine_name(machine_parts[0])
        rest = machine_parts[1].strip() if len(machine_parts) > 1 else ""
        if not rest:
            raise ValueError(
                f"Provide a repository name and task description for {machine_parts[0]}, "
                f"e.g.: /task {machine_parts[0]} dotfiles claude check config"
            )

    parts = rest.split(None, 2)
    if len(parts) < 2:
        raise ValueError(
            "Provide a repository name and task description, "
            "e.g.: /task [@imac] dotfiles claude review zsh aliases"
        )

    repo_name = parts[0].strip()
    norm_default = normalize_agent_name(default_agent)
    fallback_agent = norm_default if norm_default in CODING_AGENTS else "claude"

    second_agent = normalize_agent_name(parts[1])
    if second_agent in CODING_AGENTS:
        if len(parts) < 3 or not parts[2].strip():
            raise ValueError(f"Please provide a task description after {second_agent}.")
        return SandboxTaskRequest(
            repo_name=repo_name,
            agent=second_agent,
            prompt=parts[2].strip(),
            machine=machine,
        )

    prompt = rest[len(parts[0]) :].strip()
    return SandboxTaskRequest(
        repo_name=repo_name,
        agent=fallback_agent,
        prompt=prompt,
        machine=machine,
    )


def parse_voice_task_intent(text: str, default_agent: str = "claude") -> SandboxTaskRequest | None:
    match = VOICE_TASK_INTENT_RE.match(text.strip())
    if not match:
        return None
    raw_machine = (match.group(1) or "").strip()
    repo_name = match.group(2).strip()
    chosen_agent = normalize_agent_name(match.group(3) or "")
    prompt = match.group(4).strip()
    if not repo_name or not prompt:
        return None
    if not raw_machine and repo_name.lower() == "on":
        return None
    try:
        machine = normalize_machine_name(raw_machine) if raw_machine else None
    except ValueError:
        return None
    norm_default = normalize_agent_name(default_agent)
    fallback_agent = norm_default if norm_default in CODING_AGENTS else "claude"
    return SandboxTaskRequest(
        repo_name=repo_name,
        agent=chosen_agent if chosen_agent in CODING_AGENTS else fallback_agent,
        prompt=prompt,
        machine=machine,
    )


MAX_REPO_SCAN_DEPTH = 4
SKIP_SCAN_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        "vendor",
        "target",
        "dist",
        "build",
        "Pods",
        "DerivedData",
        "__pycache__",
        "venv",
        "copilot-worktrees",
    }
)
REMOTE_FIND_REPOS_SH = (
    'WS="$HOME/workspace"\n'
    'if [ -d "$WS" ]; then\n'
    '  find "$WS" -maxdepth 5 '
    r"\( -name '.*' ! -name '.git' -o -name node_modules -o -name vendor -o -name Pods "
    r"-o -name DerivedData -o -name target -o -name dist -o -name build "
    r"-o -name copilot-worktrees \) -prune "
    "-o -name .git -type d -print -prune 2>/dev/null "
    '| while IFS= read -r gitdir; do\n'
    '      rel="${gitdir#"$WS"/}"\n'
    '      rel="${rel%/.git}"\n'
    '      [ -n "$rel" ] && [ "$rel" != "$gitdir" ] && printf "%s\\n" "$rel"\n'
    "    done\n"
    "fi\n"
)


def _validate_repo_query(repo_name: str) -> str:
    raw = repo_name.strip()
    if not raw or raw.startswith("/") or raw.startswith("~") or "\\" in raw or "//" in raw:
        raise ValueError(
            f"Invalid repository name: {repo_name!r} (use a repo name or relative path under workspace)"
        )
    cleaned = raw.rstrip("/")
    if not cleaned:
        raise ValueError(
            f"Invalid repository name: {repo_name!r} (use a repo name or relative path under workspace)"
        )
    segments = cleaned.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise ValueError(
            f"Invalid repository name: {repo_name!r} (path traversal is not allowed)"
        )
    return cleaned


def _workspace_root_paths(workspace_root: Path | None = None) -> list[Path]:
    if workspace_root is not None:
        return [workspace_root.expanduser().resolve()]
    raw = os.environ.get("AI_WORKSPACE_ROOT", str(Path.home() / "workspace"))
    roots: list[Path] = []
    seen: set[Path] = set()
    for part in raw.split(os.pathsep):
        trimmed = part.strip()
        if not trimmed:
            continue
        resolved = Path(trimmed).expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots or [(Path.home() / "workspace").resolve()]


def _workspace_root_path(workspace_root: Path | None = None) -> Path:
    return _workspace_root_paths(workspace_root)[0]


def _scan_local_repos(
    workspace_root: Path | None = None,
    *,
    max_depth: int = MAX_REPO_SCAN_DEPTH,
) -> list[tuple[str, Path]]:
    roots = _workspace_root_paths(workspace_root)
    results: list[tuple[str, Path]] = []
    seen_paths: set[Path] = set()

    def _walk(root: Path, current: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name in SKIP_SCAN_DIRS:
                continue
            try:
                if not entry.is_dir():
                    continue
                resolved = entry.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                continue
            if (resolved / ".git").is_dir():
                if resolved not in seen_paths:
                    seen_paths.add(resolved)
                    rel = resolved.relative_to(root).as_posix()
                    results.append((rel, resolved))
                continue
            if depth < max_depth:
                _walk(root, resolved, depth + 1)

    for root in roots:
        if root.is_dir():
            _walk(root, root, 1)
    return sorted(results, key=lambda item: item[0].lower())


def _match_repo_in_catalog(
    cleaned: str,
    catalog: list[tuple[str, Any]],
    *,
    scope_label: str,
) -> tuple[str, Any]:
    lowered = cleaned.lower()
    exact_rel = [item for item in catalog if item[0] == cleaned]
    if exact_rel:
        return exact_rel[0]

    ci_rel = [item for item in catalog if item[0].lower() == lowered]
    if len(ci_rel) == 1:
        return ci_rel[0]
    if len(ci_rel) > 1:
        opts = ", ".join(item[0] for item in ci_rel)
        raise ValueError(f"Ambiguous repository {cleaned!r} on {scope_label}; specify one of: {opts}")

    if "/" not in cleaned:
        exact_base = [item for item in catalog if item[0].rsplit("/", 1)[-1] == cleaned]
        if len(exact_base) == 1:
            return exact_base[0]
        if len(exact_base) > 1:
            opts = ", ".join(item[0] for item in exact_base)
            raise ValueError(
                f"Ambiguous repository {cleaned!r} on {scope_label}; specify relative path: {opts}"
            )

        ci_base = [item for item in catalog if item[0].rsplit("/", 1)[-1].lower() == lowered]
        if len(ci_base) == 1:
            return ci_base[0]
        if len(ci_base) > 1:
            opts = ", ".join(item[0] for item in ci_base)
            raise ValueError(
                f"Ambiguous repository {cleaned!r} on {scope_label}; specify relative path: {opts}"
            )

    suggestions = [item[0] for item in catalog if lowered in item[0].lower()][:8]
    if suggestions:
        raise ValueError(
            f"Repository {cleaned!r} not found on {scope_label}. "
            f"Did you mean: {', '.join(suggestions)}?"
        )
    sample = ", ".join(item[0] for item in catalog[:15]) if catalog else "(no Git repositories found)"
    suffix = f" ... (+{len(catalog) - 15} more)" if len(catalog) > 15 else ""
    raise ValueError(
        f"Repository {cleaned!r} not found on {scope_label}. "
        f"Available ({len(catalog)}): {sample}{suffix}. "
        "Tip: run /task or /task @<machine> to browse all repos, or clone under ~/workspace."
    )


def format_repo_catalog(repos: list[str]) -> str:
    if not repos:
        return "(no Git repositories found under ~/workspace)"
    groups: dict[str, list[str]] = {}
    for rel in repos:
        if "/" in rel:
            top, rest = rel.split("/", 1)
            groups.setdefault(top, []).append(rest)
        else:
            groups.setdefault("root", []).append(rel)
    lines: list[str] = []
    if "root" in groups:
        root_items = groups.pop("root")
        lines.append(f"• root ({len(root_items)}): {', '.join(root_items)}")
    for group_name in sorted(groups, key=str.lower):
        items = groups[group_name]
        lines.append(f"• {group_name}/ ({len(items)}): {', '.join(items)}")
    lines.append("")
    lines.append(
        "Tip: pass either short name (e.g. fluxo-lpr-service) or path (e.g. fluxo/fluxo-lpr-service). "
        "Clone any Git repo under ~/workspace to make it immediately available."
    )
    return "\n".join(lines)


def list_workspace_repos(workspace_root: Path | None = None) -> list[str]:
    return [rel for rel, _ in _scan_local_repos(workspace_root)]


def resolve_workspace_repo(repo_name: str, workspace_root: Path | None = None) -> Path:
    cleaned = _validate_repo_query(repo_name)
    roots = _workspace_root_paths(workspace_root)
    if not any(r.is_dir() for r in roots):
        raise ValueError(f"Workspace directory does not exist: {roots[0]}")
    catalog = _scan_local_repos(workspace_root)
    _, resolved = _match_repo_in_catalog(cleaned, catalog, scope_label=str(roots[0]))
    return resolved


def _run_hc_exec(machine: str, script: str, *, timeout: int = 25) -> subprocess.CompletedProcess[str]:
    hc_bin = shutil.which("hc")
    if not hc_bin:
        raise ValueError("hc (herdr-core) command not found.")
    full_script = f"set -euo pipefail\n{REMOTE_PATH_EXPORT}\n{script}"
    return subprocess.run(
        [hc_bin, "exec", "--on", machine, f"bash -lc {shlex.quote(full_script)}"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def list_herdr_machines() -> list[dict[str, Any]]:
    hc_bin = shutil.which("hc")
    if not hc_bin:
        return []
    try:
        res = subprocess.run(
            [hc_bin, "machine", "ls", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return []
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return []
    machines = data.get("machines") if isinstance(data, dict) else None
    if isinstance(machines, list):
        return [m for m in machines if isinstance(m, dict)]
    return []


def list_remote_workspace_repos(machine: str) -> list[str]:
    norm = normalize_machine_name(machine)
    if norm is None:
        return list_workspace_repos()
    try:
        res = _run_hc_exec(norm, REMOTE_FIND_REPOS_SH)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Timed out querying workspace on @{norm}.") from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise ValueError(f"Failed to query repositories on @{norm}: {detail[:300]}")
    repos = sorted({ln.strip() for ln in res.stdout.splitlines() if ln.strip()}, key=str.lower)
    return repos


def resolve_remote_workspace_repo(machine: str, repo_name: str) -> tuple[str, str]:
    norm = normalize_machine_name(machine)
    if norm is None:
        local_path = resolve_workspace_repo(repo_name)
        return (str(local_path), local_path.name)

    cleaned = _validate_repo_query(repo_name)
    repos = list_remote_workspace_repos(norm)
    catalog = [(rel, rel) for rel in repos]
    matched_rel, _ = _match_repo_in_catalog(cleaned, catalog, scope_label=f"@{norm}")

    script = f'cd "$HOME/workspace/"{shlex.quote(matched_rel)} && pwd -P\n'
    try:
        res = _run_hc_exec(norm, script)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Timed out resolving repository on @{norm}.") from exc
    if res.returncode != 0 or not res.stdout.strip():
        detail = (res.stderr or res.stdout or "").strip()
        raise ValueError(f"Failed to resolve repository {matched_rel!r} on @{norm}: {detail[:300]}")
    real_path = res.stdout.strip().splitlines()[-1].strip()
    return (real_path, matched_rel)


def generate_telegram_task_id() -> str:
    stamp = datetime.now().strftime("%m%d-%H%M")
    return f"tg-{stamp}-{secrets.token_hex(2)}"


def terminal_name_for_task(task_id: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", task_id.lower()).strip("-") or "task"
    return f"ai-{slug}"[:32].rstrip("-")


def _strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


@dataclass(frozen=True)
class PendingAction:
    token: str
    user_id: int
    prompt: str
    reasons: tuple[str, ...]
    created_at: float
    expires_at: float
    kind: str = "query"
    agent: str | None = None
    metadata: dict[str, str] | None = None


class PendingActionStore:
    """In-memory single-use confirmation tokens bound to user_id with TTL."""

    def __init__(self, ttl_seconds: float = 300.0) -> None:
        self.ttl_seconds = ttl_seconds
        self._items: dict[str, PendingAction] = {}

    def create(
        self,
        user_id: int,
        prompt: str,
        reasons: Collection[str],
        now: float | None = None,
        *,
        kind: str = "query",
        agent: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> PendingAction:
        ts = time.monotonic() if now is None else now
        self.prune(now=ts)
        token = secrets.token_urlsafe(9)
        action = PendingAction(
            token=token,
            user_id=user_id,
            prompt=prompt,
            reasons=tuple(reasons),
            created_at=ts,
            expires_at=ts + self.ttl_seconds,
            kind=kind,
            agent=agent,
            metadata=dict(metadata) if metadata else None,
        )
        self._items[token] = action
        return action

    def consume(self, token: str, user_id: int, now: float | None = None) -> PendingAction | None:
        ts = time.monotonic() if now is None else now
        self.prune(now=ts)
        action = self._items.get(token)
        if action is None or action.user_id != user_id:
            return None
        del self._items[token]
        if ts > action.expires_at:
            return None
        return action

    def cancel(self, token: str, user_id: int, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        self.prune(now=ts)
        action = self._items.get(token)
        if action is None or action.user_id != user_id:
            return False
        del self._items[token]
        return True

    def prune(self, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else now
        expired = [tok for tok, item in self._items.items() if ts > item.expires_at]
        for tok in expired:
            del self._items[tok]
        return len(expired)


class WhisperTranscriber:
    """Lazy-loaded local RTX 3070 faster-whisper engine."""

    def __init__(
        self,
        model_name: str = "turbo",
        device: str = "cuda",
        compute_type: str = "float16",
    ) -> None:
        self.model_name = model_name
        self.device = device
        self.compute_type = compute_type
        self._model: Any = None
        self.active_device = device
        self.active_compute_type = compute_type

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]

        try:
            self._model = WhisperModel(
                self.model_name,
                device=self.device,
                compute_type=self.compute_type,
            )
            self.active_device = self.device
            self.active_compute_type = self.compute_type
        except Exception as exc:
            if self.device == "cuda" and os.environ.get("WHISPER_ALLOW_CPU_FALLBACK", "0") == "1":
                LOGGER.warning("CUDA Whisper load failed (%s); falling back to CPU int8", exc)
                self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
                self.active_device = "cpu"
                self.active_compute_type = "int8"
            else:
                raise
        return self._model

    def _decode_audio(self, audio_path: Path) -> Any:
        """Decode arbitrary audio (ogg/opus/mp3/wav) to 16kHz mono float32 via ffmpeg."""
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return str(audio_path)
        import numpy as np  # type: ignore[import-not-found]

        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(audio_path),
                "-f",
                "s16le",
                "-ac",
                "1",
                "-acodec",
                "pcm_s16le",
                "-ar",
                "16000",
                "-",
            ],
            capture_output=True,
            check=True,
        )
        return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0

    def transcribe(self, audio_path: Path) -> dict[str, Any]:
        model = self._ensure_model()
        audio_input = self._decode_audio(audio_path)
        t0 = time.monotonic()
        segments, info = model.transcribe(
            audio_input,
            vad_filter=True,
            beam_size=5,
        )
        text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        elapsed = round(time.monotonic() - t0, 3)
        return {
            "model": self.model_name,
            "device": self.active_device,
            "compute_type": self.active_compute_type,
            "language": getattr(info, "language", None),
            "duration_sec": round(float(getattr(info, "duration", 0.0) or 0.0), 3),
            "elapsed_sec": elapsed,
            "text": text,
        }


def _load_magpie_key() -> str:
    env_key = os.environ.get("MAGPIE_GATEWAY_KEY", "").strip()
    if env_key:
        return env_key
    key_path = Path(
        os.environ.get(
            "AI_ASSISTANT_GATEWAY_KEY_FILE",
            str(Path.home() / ".config" / "ai-workflow" / "sandbox-gateway.key"),
        )
    )
    if key_path.is_file():
        return key_path.read_text(encoding="utf-8").strip()
    return ""


def _run_http_backend(
    prompt: str,
    system_prompt: str,
    timeout: int,
    *,
    model_override: str | None = None,
) -> str:
    import httpx  # type: ignore[import-not-found]

    gateway = os.environ.get("MAGPIE_GATEWAY_URL", "http://127.0.0.1:3425").rstrip("/")
    model = model_override or os.environ.get("ASSISTANT_MODEL", "group/coding-main")
    key = _load_magpie_key()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
    }
    resp = httpx.post(f"{gateway}/v1/chat/completions", json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        return "(no response)"
    return str(choices[0].get("message", {}).get("content", "")).strip() or "(empty response)"


def _emit_osc7501(state: str) -> None:
    sys.stdout.write(f"\x1b]7501;state={state}\x1b\\")
    sys.stdout.flush()


def run_agy_stream_runner(
    req_path: Path,
    resp_path: Path,
    *,
    agy_bin: str | None = None,
) -> int:
    """Run agy --output-format stream-json inside a Herdr terminal with OSC 7501 progress."""
    req = json.loads(req_path.read_text(encoding="utf-8"))
    prompt = str(req.get("prompt") or "")
    mode = str(req.get("mode") or "plan")
    skip_permissions = bool(req.get("skip_permissions", False))
    timeout = int(req.get("timeout") or 300)

    resolved_agy = agy_bin or shutil.which("agy")
    if not resolved_agy:
        resp_path.write_text("ERROR:agy CLI not found in PATH.", encoding="utf-8")
        return 127

    sys.stdout.write("\x1b]2;agy (Telegram)\x07")
    _emit_osc7501("working")
    print(f"[Telegram /agy] Starting Antigravity CLI (mode={mode}, timeout={timeout}s)", flush=True)

    cmd = [resolved_agy, "--mode", mode]
    if skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    cmd.extend(["--output-format", "stream-json", "--print-timeout", f"{timeout}s", "-p", prompt])

    env = {**os.environ, "AGY_CLI_OSC7501": "on"}
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )

    final_response = ""
    final_error = ""
    raw_lines: list[str] = []
    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        parsed: dict[str, Any] | None = None
        if line.startswith("{"):
            try:
                candidate = json.loads(line)
                if isinstance(candidate, dict):
                    parsed = candidate
            except json.JSONDecodeError:
                parsed = None
        if parsed is None:
            raw_lines.append(line)
            print(line, flush=True)
            continue

        ev = str(parsed.get("event") or "")
        if ev == "init":
            conv_id = str(parsed.get("conversation_id") or "")
            init_info = parsed.get("init") if isinstance(parsed.get("init"), dict) else {}
            cwd = str(init_info.get("cwd") or "")
            print(f"[init] conversation={conv_id[:12]} cwd={cwd}", flush=True)
        elif ev == "step_update":
            upd = parsed.get("step_update") if isinstance(parsed.get("step_update"), dict) else {}
            idx = upd.get("step_index", "?")
            stype = str(upd.get("step_type") or "step")
            state = str(upd.get("state") or "")
            print(f"[step {idx}] {stype} -> {state}", flush=True)
            _emit_osc7501("working")
        elif ev == "result":
            res_obj = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
            final_response = str(res_obj.get("response") or "").strip()
            final_error = str(res_obj.get("error") or "").strip()
            status = str(res_obj.get("status") or "")
            print(f"[result] status={status} chars={len(final_response)}", flush=True)

    rc = proc.wait()
    if final_response:
        resp_path.write_text(final_response, encoding="utf-8")
        _emit_osc7501("done")
        return 0
    if final_error or rc != 0:
        detail = final_error or " | ".join(raw_lines[-3:]) or f"agy exited {rc}"
        resp_path.write_text(f"ERROR:{detail[:500]}", encoding="utf-8")
        _emit_osc7501("error")
        return rc or 1

    resp_path.write_text("(empty response)", encoding="utf-8")
    _emit_osc7501("done")
    return 0


def _run_agy_via_herdr(
    hc_bin: str,
    full_prompt: str,
    *,
    allow_high_risk: bool,
    timeout: int,
) -> str:
    term_name = f"tg-agy-{secrets.token_hex(2)}"
    ws_root = _workspace_root_path()
    cwd = str(ws_root) if ws_root.is_dir() else str(Path.home())
    with tempfile.TemporaryDirectory(prefix="ai-agy-herdr-") as tmpdir:
        os.chmod(tmpdir, 0o700)
        req_path = Path(tmpdir) / "req.json"
        resp_path = Path(tmpdir) / "resp.txt"
        req_payload = {
            "prompt": full_prompt,
            "mode": "auto" if allow_high_risk else "plan",
            "skip_permissions": allow_high_risk,
            "timeout": timeout,
        }
        req_path.write_text(json.dumps(req_payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(req_path, 0o600)

        launch = subprocess.run(
            [
                hc_bin,
                "run",
                "--json",
                "--bg",
                "--no-parent",
                "--name",
                term_name,
                "--cwd",
                cwd,
                "--label",
                "agent=agy",
                "--label",
                "repo=telegram-qa",
                "--label",
                f"task={term_name}",
                "--",
                sys.executable,
                str(Path(__file__).resolve()),
                "--herdr-agy-runner",
                str(req_path),
                str(resp_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if launch.returncode != 0:
            err = (launch.stderr or launch.stdout).strip()
            raise RuntimeError(f"Failed to launch agy in Herdr: {err[:400]}")

        deadline = time.monotonic() + timeout + 30
        exited = False
        try:
            while time.monotonic() < deadline:
                rem = max(5, min(60, int(deadline - time.monotonic())))
                wait_proc = subprocess.run(
                    [hc_bin, "wait", "--json", "--timeout", str(rem), term_name],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                try:
                    info = json.loads((wait_proc.stdout or "").strip() or "{}")
                except json.JSONDecodeError:
                    info = {}
                if info.get("ended") and info.get("reason") == "exit":
                    exited = True
                    break
                if wait_proc.returncode == 11:
                    exited = True
                    break
                if wait_proc.returncode not in (0, 124) and not info:
                    break

            if not exited:
                subprocess.run([hc_bin, "kill", term_name], capture_output=True, check=False)
                raise RuntimeError(f"agy timed out after {timeout}s in Herdr terminal {term_name}")

            if resp_path.is_file():
                content = resp_path.read_text(encoding="utf-8").strip()
                if content.startswith("ERROR:"):
                    raise RuntimeError(content[6:].strip() or "agy failed")
                return content or "(empty response)"

            screen = read_herdr_screen(term_name, 30)
            raise RuntimeError(f"agy exited without output: {screen[:400]}")
        finally:
            if not exited:
                subprocess.run([hc_bin, "kill", term_name], capture_output=True, check=False)
            subprocess.run([hc_bin, "rm", term_name], capture_output=True, check=False)


def _is_transient_telegram_error(exc: BaseException) -> bool:
    transient_names = {
        "TimedOut",
        "NetworkError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteTimeout",
        "PoolTimeout",
        "RemoteProtocolError",
        "ConnectError",
    }
    for cls in type(exc).__mro__:
        if cls.__name__ in transient_names:
            return True
    return False


async def retry_telegram_call(
    coro_factory: Any,
    *,
    attempts: int = 3,
    base_delay: float = 1.0,
) -> Any:
    last_exc: BaseException | None = None
    total = max(1, attempts)
    for idx in range(total):
        try:
            return await coro_factory()
        except Exception as exc:
            last_exc = exc
            if not _is_transient_telegram_error(exc) or idx + 1 >= total:
                raise
            delay = base_delay * (2**idx)
            LOGGER.warning(
                "Transient Telegram API error (%s: %s); retry %d/%d in %.1fs",
                type(exc).__name__,
                exc,
                idx + 1,
                total,
                delay,
            )
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


def build_telegram_request(*, read_timeout: float = 30.0) -> Any:
    import httpx  # type: ignore[import-not-found]
    from telegram.request import HTTPXRequest  # type: ignore[import-not-found]

    connect_timeout = float(os.environ.get("TELEGRAM_CONNECT_TIMEOUT_SEC", "20.0"))
    write_timeout = float(os.environ.get("TELEGRAM_WRITE_TIMEOUT_SEC", "30.0"))
    pool_timeout = float(os.environ.get("TELEGRAM_POOL_TIMEOUT_SEC", "15.0"))
    force_ipv4 = os.environ.get("TELEGRAM_FORCE_IPV4", "1").strip().lower() not in (
        "0",
        "false",
        "off",
        "no",
    )
    limits = httpx.Limits(
        max_connections=64,
        max_keepalive_connections=16,
        keepalive_expiry=25.0,
    )
    transport_kwargs: dict[str, Any] = {
        "retries": 3,
        "limits": limits,
    }
    if force_ipv4:
        transport_kwargs["local_address"] = "0.0.0.0"
    transport = httpx.AsyncHTTPTransport(**transport_kwargs)
    return HTTPXRequest(
        connection_pool_size=64,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        write_timeout=write_timeout,
        pool_timeout=pool_timeout,
        media_write_timeout=60.0,
        httpx_kwargs={"transport": transport},
    )


def _run_single_backend_query(
    backend: str,
    prompt: str,
    system_prompt: str,
    timeout: int,
    *,
    allow_high_risk: bool,
    query_cwd: str | None,
) -> str:
    if backend == "http":
        return _run_http_backend(prompt, system_prompt, timeout)

    if backend in ("claude", "claude-fable"):
        claude_bin = shutil.which("claude")
        if not claude_bin:
            return _run_http_backend(
                prompt, system_prompt, timeout, model_override=AGENT_DEFAULT_HTTP_MODELS[backend]
            )
        cmd = [claude_bin]
        if backend == "claude-fable":
            cmd.extend(["--model", AGENT_DEFAULT_HTTP_MODELS["claude-fable"]])
        cmd.extend(
            [
                "-p",
                prompt,
                "--append-system-prompt",
                system_prompt,
            ]
        )
        if not allow_high_risk:
            cmd.extend(["--disallowedTools", "Bash,Edit,Write,NotebookEdit"])
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                cwd=query_cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"{backend} timed out after {timeout}s in one-shot Q&A mode. "
                f"Tip: for coding or multi-step repo tasks, use /task [@machine] <repo> {backend} <prompt> "
                "so it runs asynchronously in Herdr."
            ) from exc
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            combined = err or out
            if not out or is_quota_limit_error(combined):
                raise RuntimeError(f"{backend} exited {proc.returncode}: {combined[:400]}")
        return out or "(empty response)"

    if backend == "agy":
        agy_bin = shutil.which("agy")
        if not agy_bin:
            raise RuntimeError("agy CLI not found in PATH.")
        agy_timeout = int(os.environ.get("AGY_TIMEOUT_SEC", str(max(timeout, 300))))
        full_prompt = f"{system_prompt}\n\nUser request:\n{prompt}"
        hc_bin = shutil.which("hc")
        if hc_bin and os.environ.get("AI_ASSISTANT_AGY_DIRECT", "0") != "1":
            return _run_agy_via_herdr(
                hc_bin,
                full_prompt,
                allow_high_risk=allow_high_risk,
                timeout=agy_timeout,
            )
        if allow_high_risk:
            cmd = [
                agy_bin,
                "--mode",
                "auto",
                "--dangerously-skip-permissions",
                "--print-timeout",
                f"{agy_timeout}s",
                "-p",
                full_prompt,
            ]
        else:
            cmd = [
                agy_bin,
                "--mode",
                "plan",
                "--print-timeout",
                f"{agy_timeout}s",
                "-p",
                full_prompt,
            ]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                cwd=query_cwd,
                capture_output=True,
                text=True,
                timeout=agy_timeout + 15,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"agy timed out after {agy_timeout}s in one-shot Q&A mode. "
                "Tip: for coding or multi-step repo tasks, use /task [@machine] <repo> agy <prompt> "
                "so it runs asynchronously in Herdr."
            ) from exc
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            combined = err or out
            if not out or is_quota_limit_error(combined):
                raise RuntimeError(f"agy exited {proc.returncode}: {combined[:400]}")
        return out or "(empty response)"

    if backend == "gemini":
        gemini_bin = shutil.which("gemini")
        if not gemini_bin:
            return _run_http_backend(
                prompt, system_prompt, timeout, model_override=AGENT_DEFAULT_HTTP_MODELS["gemini"]
            )
        full_prompt = f"{system_prompt}\n\nUser request:\n{prompt}"
        try:
            proc = subprocess.run(
                [gemini_bin, "-p", full_prompt],
                stdin=subprocess.DEVNULL,
                cwd=query_cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"gemini timed out after {timeout}s in one-shot Q&A mode. "
                "Tip: for coding or multi-step repo tasks, use /task [@machine] <repo> gemini <prompt> "
                "so it runs asynchronously in Herdr."
            ) from exc
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            combined = err or out
            if not out or is_quota_limit_error(combined):
                raise RuntimeError(f"gemini exited {proc.returncode}: {combined[:400]}")
        return out or "(empty response)"

    if backend == "codex":
        codex_bin = shutil.which("codex")
        if not codex_bin:
            return _run_http_backend(
                prompt, system_prompt, timeout, model_override=AGENT_DEFAULT_HTTP_MODELS["codex"]
            )
        full_prompt = f"{system_prompt}\n\nUser request:\n{prompt}"
        sandbox_mode = "workspace-write" if allow_high_risk else "read-only"
        with tempfile.TemporaryDirectory(prefix="ai-codex-exec-") as tmpdir:
            out_file = Path(tmpdir) / "last_message.txt"
            cmd = [
                codex_bin,
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "-s",
                sandbox_mode,
                "-o",
                str(out_file),
                full_prompt,
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    cwd=query_cwd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"codex timed out after {timeout}s in one-shot Q&A mode. "
                    "Tip: for coding or multi-step repo tasks, use /task [@machine] <repo> codex <prompt> "
                    "so it runs asynchronously in Herdr."
                ) from exc
            out = out_file.read_text(encoding="utf-8").strip() if out_file.is_file() else ""
            if not out:
                out = (proc.stdout or "").strip()
            err = (proc.stderr or "").strip()
            if proc.returncode != 0:
                combined = err or out
                if not out or is_quota_limit_error(combined):
                    raise RuntimeError(f"codex exec exited {proc.returncode}: {combined[:400]}")
            return out or "(empty response)"

    raise ValueError(f"Unsupported ASSISTANT_BACKEND: {backend!r}")


def run_assistant_query(
    prompt: str,
    *,
    allow_high_risk: bool = False,
    backend_override: str | None = None,
) -> str:
    requested = normalize_agent_name(backend_override or os.environ.get("ASSISTANT_BACKEND", "claude"))
    timeout = int(os.environ.get("ASSISTANT_TIMEOUT_SEC", "300"))
    system_prompt = CONFIRMED_SYSTEM_PROMPT if allow_high_risk else READONLY_SYSTEM_PROMPT
    ws_root = _workspace_root_path()
    query_cwd = str(ws_root) if ws_root.is_dir() else None

    chain = FAILOVER_CHAINS.get(requested, (requested,))
    snap = (
        {}
        if len(chain) <= 1 or os.environ.get("AI_ASSISTANT_DISABLE_QUOTA_PRECHECK", "0") == "1"
        else _read_magpie_quota_snapshot()
    )

    last_exc: BaseException | None = None
    for idx, candidate in enumerate(chain):
        has_next = idx + 1 < len(chain)
        if has_next:
            skip_reason = _precheck_skip_reason(candidate, snap)
            if skip_reason:
                LOGGER.warning("Pre-flight failover skipping %s (%s)", candidate, skip_reason)
                continue
        try:
            answer = _run_single_backend_query(
                candidate,
                prompt,
                system_prompt,
                timeout,
                allow_high_risk=allow_high_risk,
                query_cwd=query_cwd,
            )
            if candidate != requested:
                return f"[Auto-failover: {requested} -> {candidate}]\n{answer}"
            return answer
        except Exception as exc:
            last_exc = exc
            if has_next and (
                is_quota_limit_error(exc) or (candidate == "agy" and "not found" in str(exc).lower())
            ):
                LOGGER.warning("Runtime failover from %s due to quota/availability error: %s", candidate, exc)
                continue
            raise

    assert last_exc is not None
    raise last_exc


def start_sandbox_coding_task(
    repo_path: Path | str,
    task_id: str,
    agent: str,
    user_prompt: str,
    *,
    machine: str | None = None,
) -> dict[str, str]:
    ai_task_bin = shutil.which("ai-task")
    if not ai_task_bin:
        raise RuntimeError("ai-task command not found; make sure Home Manager environment is active.")
    wrapped_prompt = f"{user_prompt.strip()}{SANDBOX_TASK_SUFFIX}"
    cmd = [
        ai_task_bin,
        "start",
        str(repo_path),
        task_id,
    ]
    if machine:
        cmd.extend(["--on", machine])
    cmd.extend(
        [
            "--agent",
            agent,
            "--prompt",
            wrapped_prompt,
            "--json",
        ]
    )
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        target = f" on @{machine}" if machine else ""
        raise RuntimeError(f"Timed out starting sandbox task{target} after 90s.") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Failed to start sandbox task: {detail[:500]}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    for line in reversed(lines):
        try:
            data = json.loads(line)
            if isinstance(data, dict) and "terminal" in data:
                return {str(k): str(v) for k, v in data.items()}
        except json.JSONDecodeError:
            continue
    raise RuntimeError(f"Failed to parse ai-task start output: {proc.stdout[:300]}")


def _resolve_repo_from_worktree(wt: Path) -> Path | None:
    res = subprocess.run(
        ["git", "-C", str(wt), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return None
    git_common = Path(res.stdout.strip())
    return git_common.parent if git_common.name == ".git" else None


def find_task_context(
    target: str,
    *,
    worktree_root: Path = DEFAULT_WORKTREE_ROOT,
) -> tuple[str | None, str, str, str | None]:
    """Return (repo_ref_or_none, task_id, terminal_ref, machine_or_none) from a task_id or Herdr ref."""
    cleaned = target.strip()
    hc_bin = shutil.which("hc")
    explicit_machine: str | None = None
    term_part = cleaned
    if "/" in cleaned:
        mach_raw, term_part = cleaned.split("/", 1)
        try:
            explicit_machine = normalize_machine_name(mach_raw)
        except ValueError:
            explicit_machine = None

    bare_task = term_part[3:] if term_part.startswith("ai-") else term_part
    derived_term = terminal_name_for_task(term_part)

    candidates: list[str] = []
    if explicit_machine is not None:
        candidates.append(f"{explicit_machine}/{term_part}")
        if derived_term != term_part:
            candidates.append(f"{explicit_machine}/{derived_term}")
    else:
        candidates.append(cleaned)
        if derived_term != cleaned:
            candidates.append(derived_term)
        for m in list_herdr_machines():
            m_name = str(m.get("name") or "").strip()
            if not m_name:
                continue
            candidates.append(f"{m_name}/{derived_term}")
            if term_part != derived_term:
                candidates.append(f"{m_name}/{term_part}")

    seen: set[str] = set()
    unique_candidates: list[str] = []
    for cand in candidates:
        if cand not in seen:
            seen.add(cand)
            unique_candidates.append(cand)

    if hc_bin:
        for cand in unique_candidates:
            res = subprocess.run(
                [hc_bin, "get", "--json", cand],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                try:
                    info = json.loads(res.stdout)
                except json.JSONDecodeError:
                    info = {}
                labels = info.get("labels") or {}
                raw_machine = labels.get("machine")
                machine = normalize_machine_name(raw_machine) if raw_machine else None
                if machine is None and "/" in cand:
                    machine = normalize_machine_name(cand.split("/", 1)[0])
                term = str(info.get("address") or info.get("name") or cand)
                if machine is not None and "/" not in term:
                    term = f"{machine}/{term}"
                task_id = str(labels.get("task") or bare_task)
                repo_path_s = labels.get("repo_path")
                if machine is not None:
                    return (str(repo_path_s) if repo_path_s else None, task_id, term, machine)
                if repo_path_s and Path(repo_path_s).is_dir():
                    return (str(repo_path_s), task_id, term, None)
                wt_s = labels.get("worktree") or info.get("cwd")
                if wt_s and Path(wt_s).is_dir():
                    repo = _resolve_repo_from_worktree(Path(wt_s))
                    if repo is not None:
                        return (str(repo), task_id, term, None)
                return (None, task_id, term, None)

    if explicit_machine is None:
        root = worktree_root.expanduser()
        if root.is_dir():
            suffix = f"-{bare_task}"
            for entry in sorted(root.iterdir()):
                if entry.is_dir() and entry.name.endswith(suffix):
                    repo = _resolve_repo_from_worktree(entry)
                    if repo is not None:
                        return (str(repo), bare_task, terminal_name_for_task(bare_task), None)

    fallback_term = derived_term if not re.match(r"^t\d+", term_part) else term_part
    if explicit_machine is not None:
        fallback_term = f"{explicit_machine}/{fallback_term}"
    return (None, bare_task, fallback_term, explicit_machine)


def read_herdr_screen(target: str, lines: int = 45) -> str:
    hc_bin = shutil.which("hc")
    if not hc_bin:
        return "hc (herdr-core) command not found."
    res = subprocess.run(
        [hc_bin, "read", "--lines", str(lines), target],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        return f"Failed to read terminal {target}: {err[:400]}"
    cleaned = _strip_ansi(res.stdout).strip()
    return cleaned[-3200:] if cleaned else "(no visible terminal output)"


def read_task_diff(
    repo_path: Path | str,
    task_id: str,
    *,
    machine: str | None = None,
) -> str:
    ai_task_bin = shutil.which("ai-task")
    if not ai_task_bin:
        return "ai-task command not found."
    cmd = [ai_task_bin, "diff", str(repo_path), task_id]
    if machine:
        cmd.extend(["--on", machine])
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    out = (res.stdout or res.stderr).strip()
    return out[-3200:] if out else "(no changes or commits yet)"


def clean_sandbox_task(
    repo_path: Path | str,
    task_id: str,
    *,
    delete_branch: bool,
    machine: str | None = None,
) -> str:
    ai_task_bin = shutil.which("ai-task")
    if not ai_task_bin:
        raise RuntimeError("ai-task command not found.")
    cmd = [ai_task_bin, "clean", str(repo_path), task_id, "--force"]
    if machine:
        cmd.extend(["--on", machine])
    if delete_branch:
        cmd.append("--delete-branch")
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"Cleanup failed: {detail[:400]}")
    return (res.stdout or f"Cleaned sandbox task {task_id}").strip()


def list_active_tasks_report() -> str:
    ai_task_bin = shutil.which("ai-task")
    if not ai_task_bin:
        return "ai-task command not found."
    res = subprocess.run([ai_task_bin, "ls"], capture_output=True, text=True, check=False)
    out = (res.stdout or res.stderr).strip()
    return out or "(no active sandbox tasks)"


def _format_reset_time(raw_iso: str | None) -> str:
    if not raw_iso:
        return ""
    try:
        dt = datetime.fromisoformat(raw_iso.replace("Z", "+00:00"))
        local_dt = dt.astimezone()
        return local_dt.strftime("%m-%d %H:%M")
    except ValueError:
        return raw_iso[:16]


def _progress_bar(used_pct: float, width: int = 10) -> str:
    clamped = max(0.0, min(100.0, float(used_pct)))
    filled = round((clamped / 100.0) * width)
    return "█" * filled + "░" * (width - filled)


def format_quota_entries(entries: list[dict[str, Any]]) -> str:
    if not entries:
        return "📊 No signed-in Magpie subscription accounts found."
    lines = ["📊 Subscription Quota Status (Magpie):"]
    for item in entries:
        name = str(item.get("name") or item.get("provider") or "unknown")
        plan = str(item.get("plan") or "").strip()
        header = f"\n• {name} ({plan})" if plan else f"\n• {name}"
        lines.append(header)

        windows = item.get("windows") or []
        if windows:
            for win in windows:
                wname = str(win.get("name") or "quota")
                used = win.get("used")
                remaining = win.get("remaining")
                display = str(win.get("display") or "").strip()
                reset_str = _format_reset_time(win.get("resetsAt"))
                if isinstance(used, (int, float)) and isinstance(remaining, (int, float)):
                    bar = _progress_bar(used)
                    detail = f"Used {used:.0f}% | Remaining {remaining:.0f}%"
                    if display:
                        detail += f" ({display})"
                    part = f"  - {wname}: [{bar}] {detail}"
                elif display:
                    part = f"  - {wname}: {display}"
                else:
                    part = f"  - {wname}: status unknown"
                if reset_str:
                    part += f" ↻ {reset_str}"
                lines.append(part)
            continue

        err = str(item.get("error") or "").strip()
        if err:
            if "#3501" in err or "not supported for Gemini Code Assist" in err:
                lines.append(
                    "  ⚠️ Gemini CLI direct login requires an enterprise license (#3501). "
                    "Use official /agy for Google AI Ultra (do not import Antigravity OAuth into proxies)."
                )
            else:
                lines.append(f"  ⚠️ {err[:160]}")
        else:
            lines.append("  (no quota window data)")
    return "\n".join(lines)


def collect_agy_quota_section() -> str:
    agy_bin = shutil.which("agy")
    if not agy_bin:
        return ""
    try:
        res = subprocess.run(
            [agy_bin, "usage"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "\n• Antigravity CLI (Official Direct)\n  - Timed out querying `agy usage`."
    raw = _strip_ansi((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    if not raw:
        return "\n• Antigravity CLI (Official Direct)\n  - No output returned by `agy usage`."
    if "Please sign in" in raw:
        return (
            "\n• Antigravity CLI (Official Direct)\n"
            "  - Not signed in yet (launch `agy` once in a host terminal to sign in)."
        )
    body = "\n".join(f"  {ln.strip()}" for ln in raw.splitlines() if ln.strip())
    return f"\n• Antigravity CLI (Official Direct)\n{body}"


def collect_quota_report(provider_filter: str | None = None) -> str:
    if provider_filter and provider_filter.strip().lower() in ("agy", "antigravity"):
        section = collect_agy_quota_section()
        return f"📊 Subscription Quota Status:{section}" if section else "❌ agy CLI not found."

    magpie_bin = shutil.which("magpie")
    if not magpie_bin:
        section = collect_agy_quota_section()
        return f"📊 Subscription Quota Status:{section}" if section else "❌ magpie command not found."
    cmd = [magpie_bin, "quota"]
    if provider_filter:
        cleaned = provider_filter.strip().lower()
        if not QUOTA_PROVIDER_RE.match(cleaned):
            return f"❌ Invalid provider name: {provider_filter!r}"
        cmd.append(cleaned)
    res = subprocess.run([*cmd, "--json"], capture_output=True, text=True, timeout=30, check=False)
    report = ""
    if res.returncode == 0 and res.stdout.strip():
        try:
            data = json.loads(res.stdout)
            if isinstance(data, list):
                report = format_quota_entries(data)
            elif isinstance(data, dict):
                report = format_quota_entries([data])
        except json.JSONDecodeError:
            pass
    if not report:
        fallback = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        report = _strip_ansi(fallback.stdout or fallback.stderr).strip() or "(unable to fetch quota status)"

    if not provider_filter:
        agy_section = collect_agy_quota_section()
        if agy_section:
            report = f"{report}\n{agy_section}"
    return report


def collect_usage_report(period: str | None = None) -> str:
    magpie_bin = shutil.which("magpie")
    if not magpie_bin:
        return "❌ magpie command not found."
    if period:
        p = period.strip().lower()
        if p not in USAGE_PERIODS:
            return f"❌ Unsupported period: {period!r} (valid: {', '.join(USAGE_PERIODS)})"
        res = subprocess.run(
            [magpie_bin, "usage", p],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        out = _strip_ansi(res.stdout or res.stderr).strip()
        return f"📈 Magpie Usage ({p}):\n{out or '(no usage records yet)'}"

    sections: list[str] = []
    for p, title in (("today", "📈 Usage Today (today)"), ("7d", "📈 Usage Last 7 Days (7d)")):
        res = subprocess.run(
            [magpie_bin, "usage", p],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        out = _strip_ansi(res.stdout or res.stderr).strip()
        sections.append(f"{title}\n{out or '(no usage records yet)'}")
    return "\n\n".join(sections)


def collect_machines_report() -> str:
    lines = ["🖧 Federated Herdr Machines:", "• @hub (local) - Gentoo Desktop Hub (Magpie + Whisper + Telegram)"]
    machines = list_herdr_machines()
    if machines:
        for m in machines:
            name = str(m.get("name") or "unknown")
            state = str(m.get("state") or "unknown")
            host = str(m.get("host") or "")
            target = str(m.get("target") or "")
            version = str(m.get("version") or "")
            icon = "🟢" if state == "connected" else "🔴"
            detail = f"{host} [{target}]" if host else target
            ver_s = f" · hc {version}" if version else ""
            lines.append(f"• {icon} @{name} ({state}) - {detail}{ver_s}")
    else:
        hc_bin = shutil.which("hc")
        if hc_bin:
            res = subprocess.run([hc_bin, "machine", "ls"], capture_output=True, text=True, check=False)
            raw = _strip_ansi(res.stdout or res.stderr).strip()
            if raw:
                lines.append(raw)
            else:
                lines.append("• (no remote machines registered)")
        else:
            lines.append("• (hc command not found)")
    lines.append("")
    lines.append("Dispatch: /task @<machine> <repo> [claude|agy|codex|gemini] <prompt>")
    lines.append("List remote repos: /task @imac  or  /task @laptop")
    return "\n".join(lines)


def collect_system_status(default_agent: str) -> str:
    lines = ["🖥️ Gentoo AI Hub Status:", f"• Default Q&A Agent: {default_agent}"]
    magpie_bin = shutil.which("magpie")
    if magpie_bin:
        res = subprocess.run([magpie_bin, "status"], capture_output=True, text=True, check=False)
        status_line = (res.stdout or res.stderr).strip().splitlines()[:1]
        lines.append(f"• Magpie: {status_line[0] if status_line else 'unknown'}")
    hc_bin = shutil.which("hc")
    if hc_bin:
        res = subprocess.run([hc_bin, "ls", "--table"], capture_output=True, text=True, check=False)
        rows = [ln for ln in res.stdout.splitlines() if ln.strip()]
        lines.append(f"• Herdr: {max(len(rows) - 1, 0)} active terminal(s)")
    machines = list_herdr_machines()
    if machines:
        summary = ", ".join(
            f"@{m.get('name', '?')} ({m.get('state', '?')})" for m in machines
        )
        lines.append(f"• Federated Machines: {summary}")
    nvidia_bin = shutil.which("nvidia-smi")
    if nvidia_bin:
        res = subprocess.run(
            [nvidia_bin, "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            check=False,
        )
        gpu = (res.stdout or "").strip().splitlines()[:1]
        if gpu:
            lines.append(f"• GPU: {gpu[0]}")
    repos = list_workspace_repos()
    if repos:
        lines.append(f"• Hub Repos ({len(repos)}): {', '.join(repos[:12])}")
    return "\n".join(lines)


def _split_telegram_chunks(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    return chunks


def run_bot() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("ai-assistant: TELEGRAM_BOT_TOKEN is required.", file=sys.stderr)
        return 2

    allowed_ids = parse_allowed_user_ids(
        os.environ.get("TELEGRAM_ALLOWED_USER_IDS") or os.environ.get("TELEGRAM_USER_ID")
    )
    if not allowed_ids:
        print(
            "ai-assistant: TELEGRAM_USER_ID (or TELEGRAM_ALLOWED_USER_IDS) must be configured.",
            file=sys.stderr,
        )
        return 2

    from telegram import (  # type: ignore[import-not-found]
        BotCommand,
        InlineKeyboardButton,
        InlineKeyboardMarkup,
        MenuButtonCommands,
        Update,
    )
    from telegram.ext import (  # type: ignore[import-not-found]
        Application,
        CallbackQueryHandler,
        CommandHandler,
        ContextTypes,
        MessageHandler,
        filters,
    )

    transcriber = WhisperTranscriber(
        model_name=os.environ.get("WHISPER_MODEL", "turbo"),
        device=os.environ.get("WHISPER_DEVICE", "cuda"),
        compute_type=os.environ.get("WHISPER_COMPUTE_TYPE", "float16"),
    )
    pending = PendingActionStore(ttl_seconds=float(os.environ.get("CONFIRM_TTL_SEC", "300")))
    default_backend_env = normalize_agent_name(os.environ.get("ASSISTANT_BACKEND", "claude"))
    if default_backend_env not in SUPPORTED_AGENTS:
        default_backend_env = "claude"
    user_default_agent: dict[int, str] = {}
    active_monitors: dict[str, asyncio.Task[None]] = {}

    def get_user_agent(user_id: int) -> str:
        return user_default_agent.get(user_id, default_backend_env)

    def check_auth(update: Update) -> int | None:
        user = update.effective_user
        uid = user.id if user else None
        if not is_authorized_user(uid, allowed_ids):
            LOGGER.warning("Blocked unauthorized Telegram user_id=%r", uid)
            return None
        return uid

    async def safe_reply(target_msg: Any, text: str, **kwargs: Any) -> Any:
        return await retry_telegram_call(lambda: target_msg.reply_text(text, **kwargs))

    async def safe_edit(target_msg: Any, text: str, **kwargs: Any) -> Any:
        return await retry_telegram_call(lambda: target_msg.edit_text(text, **kwargs))

    async def try_delete(target_msg: Any) -> None:
        if target_msg is None:
            return
        try:
            await retry_telegram_call(lambda: target_msg.delete(), attempts=2, base_delay=0.5)
        except Exception:
            LOGGER.debug("Ignoring failed status message deletion", exc_info=True)

    async def send_long(reply_fn: Any, text: str, *, reply_markup: Any = None) -> None:
        chunks = _split_telegram_chunks(text)
        for idx, chunk in enumerate(chunks):
            if reply_markup is not None and idx == len(chunks) - 1:
                await retry_telegram_call(lambda c=chunk: reply_fn(c, reply_markup=reply_markup))
            else:
                await retry_telegram_call(lambda c=chunk: reply_fn(c))

    async def monitor_herdr_task_and_notify(
        bot: Any,
        chat_id: int,
        task_info: dict[str, str],
    ) -> None:
        hc_bin = shutil.which("hc")
        if not hc_bin:
            return
        term_name = task_info["terminal"]
        task_id = task_info["task_id"]
        repo_ref = task_info["repo"]
        repo_name = task_info.get("repo_name", Path(repo_ref).name)
        agent = task_info.get("agent", "claude")
        machine = normalize_machine_name(task_info.get("machine"))
        max_sec = int(os.environ.get("TASK_MONITOR_MAX_SEC", "3600"))
        deadline = time.monotonic() + max_sec

        try:
            while time.monotonic() < deadline:
                proc = await asyncio.create_subprocess_exec(
                    hc_bin,
                    "wait",
                    "--json",
                    "--timeout",
                    "60",
                    term_name,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout_b, stderr_b = await proc.communicate()
                if proc.returncode != 0 and not stdout_b:
                    LOGGER.warning(
                        "hc wait failed for %s (rc=%s): %s",
                        term_name,
                        proc.returncode,
                        stderr_b.decode(errors="replace").strip(),
                    )
                    return
                try:
                    result = json.loads(stdout_b.decode(errors="replace").strip() or "{}")
                except json.JSONDecodeError:
                    result = {}
                if not result.get("ended"):
                    continue

                reason = str(result.get("reason") or "status")
                status_word = str(result.get("status") or "")
                exit_code = result.get("exit_code")
                if reason == "exit":
                    header = f"⏹️ Sandbox task exited (exit={exit_code})"
                elif status_word in ("blocked", "error"):
                    header = f"⚠️ Sandbox task needs attention (status={status_word})"
                else:
                    header = f"✅ Sandbox task turn completed (status={status_word or reason})"

                screen = await asyncio.to_thread(read_herdr_screen, term_name, 35)
                diff_summary = await asyncio.to_thread(
                    read_task_diff, repo_ref, task_id, machine=machine
                )
                machine_label = f"@{machine}" if machine else "@hub"
                body = (
                    f"{header}\n"
                    f"• Machine: {machine_label} | Repo: {repo_name} | Agent: {agent}\n"
                    f"• Task: {task_id} (terminal: `{term_name}`)\n\n"
                    f"[Git Diff Summary]\n{diff_summary[:1200]}\n\n"
                    f"[Latest Terminal Output]\n{screen[-1400:]}"
                )
                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("📄 View Diff", callback_data=f"taskdiff:{task_id}"),
                            InlineKeyboardButton("🖥️ View Screen", callback_data=f"taskpeek:{term_name}"),
                        ],
                        [
                            InlineKeyboardButton("🧹 Clean Sandbox", callback_data=f"taskclean:{task_id}"),
                        ],
                    ]
                )
                chunks = _split_telegram_chunks(body)
                for idx, chunk in enumerate(chunks):
                    markup = keyboard if idx == len(chunks) - 1 else None
                    await retry_telegram_call(
                        lambda c=chunk, m=markup: bot.send_message(
                            chat_id=chat_id, text=c, reply_markup=m
                        )
                    )
                return

            await retry_telegram_call(
                lambda: bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"⏱️ Sandbox task {task_id} (terminal {term_name}) has been running for over "
                        f"{max_sec // 60} minutes; auto-watch stopped. "
                        f"Use /peek {task_id} or `hc attach {term_name}` to inspect."
                    ),
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Background monitor failed for terminal %s", term_name)
        finally:
            active_monitors.pop(term_name, None)

    def schedule_task_monitor(bot: Any, chat_id: int, task_info: dict[str, str]) -> None:
        term = task_info["terminal"]
        prev = active_monitors.get(term)
        if prev is not None and not prev.done():
            prev.cancel()
        active_monitors[term] = asyncio.create_task(
            monitor_herdr_task_and_notify(bot, chat_id, task_info)
        )

    async def launch_sandbox_task_now(
        bot: Any,
        chat_id: int,
        reply_fn: Any,
        repo_ref: Path | str,
        task_id: str,
        agent: str,
        prompt: str,
        *,
        machine: str | None = None,
    ) -> None:
        task_info = await asyncio.to_thread(
            start_sandbox_coding_task,
            repo_ref,
            task_id,
            agent,
            prompt,
            machine=machine,
        )
        schedule_task_monitor(bot, chat_id, task_info)
        target_label = f"@{machine}" if machine else "@hub"
        failover_reason = task_info.get("failover_reason", "").strip()
        failover_line = f"• Auto-Failover: {failover_reason}\n" if failover_reason else ""
        await retry_telegram_call(
            lambda: reply_fn(
                "🚀 Started isolated sandbox coding task:\n"
                f"• Machine: {target_label}\n"
                f"• Repo: {task_info['repo_name']}\n"
                f"• Agent: {task_info['agent']}\n"
                f"{failover_line}"
                f"• Isolation: {task_info.get('isolation', 'sandbox+git-worktree')}\n"
                f"• Branch: {task_info['branch']}\n"
                f"• Task ID: {task_info['task_id']}\n"
                f"• Herdr Terminal: {task_info['terminal']}\n"
                f"You will be notified when the turn finishes or blocks. "
                f"Use /peek {task_id}, /send {task_id} <msg>, or `hc attach {task_info['terminal']}`."
            )
        )

    async def propose_or_start_task(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        user_id: int,
        req: SandboxTaskRequest,
    ) -> None:
        message = update.effective_message
        chat = update.effective_chat
        if message is None or chat is None:
            return
        wait_msg: Any = None
        try:
            if req.machine:
                try:
                    wait_msg = await safe_reply(
                        message, f"⏳ Checking repository {req.repo_name!r} on @{req.machine}..."
                    )
                except Exception:
                    wait_msg = None
                repo_ref, repo_name = await asyncio.to_thread(
                    resolve_remote_workspace_repo, req.machine, req.repo_name
                )
            else:
                local_path = resolve_workspace_repo(req.repo_name)
                repo_ref, repo_name = (str(local_path), local_path.name)
        except ValueError as exc:
            if wait_msg is not None:
                try:
                    await safe_edit(wait_msg, f"❌ {exc}")
                    return
                except Exception:
                    pass
            await safe_reply(message, f"❌ {exc}")
            return
        finally:
            if wait_msg is not None:
                await try_delete(wait_msg)

        task_id = generate_telegram_task_id()
        require_confirm = os.environ.get("TASK_REQUIRE_CONFIRM", "1").strip().lower() not in (
            "0",
            "false",
            "off",
            "no",
        )
        if not require_confirm:
            try:
                await launch_sandbox_task_now(
                    context.bot,
                    chat.id,
                    message.reply_text,
                    repo_ref,
                    task_id,
                    req.agent,
                    req.prompt,
                    machine=req.machine,
                )
            except Exception as exc:
                LOGGER.exception("Failed to start sandbox task")
                await safe_reply(message, f"❌ {exc}")
            return

        action = pending.create(
            user_id=user_id,
            prompt=req.prompt,
            reasons=("sandbox_coding_task",),
            kind="sandbox_task",
            agent=req.agent,
            metadata={
                "repo": repo_ref,
                "repo_name": repo_name,
                "task_id": task_id,
                "machine": req.machine or "",
            },
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🚀 Launch Sandbox Task", callback_data=f"confirm:{action.token}"),
                    InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{action.token}"),
                ]
            ]
        )
        if req.agent == "agy":
            isolation_desc = (
                "Git Worktree + Official agy --sandbox (direct Google auth, no OAuth proxy)"
            )
        elif req.machine:
            isolation_desc = (
                "Remote Sandbox (bwrap/sandbox-exec) + Git Worktree + Local Redacting Magpie"
            )
        else:
            isolation_desc = "Bubblewrap + Git Worktree (no SSH/secrets, git push disabled)"
        machine_label = f"@{req.machine}" if req.machine else "@hub"
        await safe_reply(
            message,
            "📦 Confirm isolated sandbox coding task?\n"
            f"• Machine: {machine_label}\n"
            f"• Repo: {repo_name}\n"
            f"• Agent: {req.agent}\n"
            f"• Branch: ai/{task_id}\n"
            f"• Isolation: {isolation_desc}\n"
            f"• Prompt: {req.prompt[:500]}\n"
            f"(Expires in {int(pending.ttl_seconds)}s)",
            reply_markup=keyboard,
        )

    async def process_prompt(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        user_id: int,
        prompt: str,
        *,
        agent_override: str | None = None,
    ) -> None:
        message = update.effective_message
        if message is None:
            return

        effective_default = normalize_agent_name(agent_override or get_user_agent(user_id))
        voice_task = parse_voice_task_intent(prompt, default_agent=effective_default)
        if voice_task is not None:
            await propose_or_start_task(update, context, user_id, voice_task)
            return

        if agent_override is None:
            detected_agent, cleaned_prompt = parse_agent_prefix(prompt)
            if detected_agent is not None:
                agent_override = detected_agent
                prompt = cleaned_prompt

        chosen_agent = normalize_agent_name(agent_override or get_user_agent(user_id))
        high_risk, reasons = classify_risk(prompt)
        if high_risk:
            action = pending.create(
                user_id=user_id,
                prompt=prompt,
                reasons=reasons,
                kind="query",
                agent=chosen_agent,
            )
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ Confirm Execute", callback_data=f"confirm:{action.token}"),
                        InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{action.token}"),
                    ]
                ]
            )
            await safe_reply(
                message,
                "⚠️ High-risk action detected. Confirmation required:\n"
                f"• Agent: {chosen_agent}\n"
                f"• Risk categories: {', '.join(reasons)}\n"
                f"• Request: {prompt[:500]}\n"
                f"(Expires in {int(pending.ttl_seconds)}s)",
                reply_markup=keyboard,
            )
            return

        status_text = (
            "⏳ [agy] Running in Herdr (check Herdr App or /tasks for live progress)..."
            if chosen_agent == "agy"
            else f"⏳ [{chosen_agent}] Processing..."
        )
        status_msg: Any = None
        try:
            status_msg = await safe_reply(message, status_text)
        except Exception as exc:
            LOGGER.warning("Failed to send processing status message (%s); continuing query", exc)

        try:
            answer = await asyncio.to_thread(
                run_assistant_query,
                prompt,
                allow_high_risk=False,
                backend_override=chosen_agent,
            )
            await try_delete(status_msg)
            await send_long(message.reply_text, f"[{chosen_agent}]\n{answer}")
        except Exception as exc:
            LOGGER.exception("Assistant query failed")
            err_text = f"❌ [{chosen_agent}] Execution failed: {exc}"
            if status_msg is not None:
                try:
                    await safe_edit(status_msg, err_text)
                    return
                except Exception:
                    pass
            await safe_reply(message, err_text)

    def build_main_menu_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📊 Quotas", callback_data="menucmd:quota"),
                    InlineKeyboardButton("📈 Usage", callback_data="menucmd:usage"),
                ],
                [
                    InlineKeyboardButton("🤖 Switch Agent", callback_data="menucmd:agent"),
                    InlineKeyboardButton("📋 Active Tasks", callback_data="menucmd:tasks"),
                ],
                [
                    InlineKeyboardButton("🖥️ Hub Status", callback_data="menucmd:status"),
                    InlineKeyboardButton("🖧 Machines", callback_data="menucmd:machines"),
                ],
                [
                    InlineKeyboardButton("🌅 Daily Briefing", callback_data="menucmd:briefing"),
                ],
            ]
        )

    def build_quota_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 Refresh Quotas", callback_data="menucmd:quota"),
                    InlineKeyboardButton("📈 Token Usage", callback_data="menucmd:usage"),
                ]
            ]
        )

    def build_usage_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 Today / 7d", callback_data="menucmd:usage"),
                    InlineKeyboardButton("📅 Last 30d", callback_data="menucmd:usage30d"),
                ],
                [
                    InlineKeyboardButton("📊 Subscription Quotas", callback_data="menucmd:quota"),
                ],
            ]
        )

    async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        uid = check_auth(update)
        if uid is None or update.effective_message is None:
            return
        await update.effective_message.reply_text(
            "👋 Gentoo AI Assistant & Remote Dispatcher is ready.\n\n"
            "[Quick Panel & Subscription Quotas]\n"
            "• /menu (interactive button control panel)\n"
            "• /quota [claude|codex|agy] (subscription allowance & reset times)\n"
            "• /usage [today|7d|30d|all] (token and request statistics)\n\n"
            "[Agent Q&A (Read-Only Safe Mode)]\n"
            "• /claude, /fable, /agy, /gemini, /codex <question> "
            "(one-shot query; omit question to switch default)\n"
            "• /agent [claude|claude-fable|agy|gemini|codex|http] (show or switch default Q&A agent)\n"
            "• Failover: claude (opus-5-5 -> agy -> codex); /fable (fable-5-2 -> opus-5-5 -> agy -> codex)\n"
            "• Voice/text prefixes supported: @agy ..., @claude-fable ..., ask codex ..., use claude ...\n\n"
            "[Remote Sandbox Coding Tasks (Hub + Federated Machines)]\n"
            "• /task [@machine] <repo> [claude|claude-fable|agy|gemini|codex] <description>\n"
            "• List remote repos: /task @imac  or  /task @laptop\n"
            "• Voice supported: \"dispatch on imac iOS with claude ...\"\n"
            "• /machines (connected hosts) | /tasks (active list)\n"
            "• /peek <id> (screen) | /send <id> <msg> | /diff <id> | /clean <id>\n\n"
            "[Other]\n"
            "• /status (Magpie, Herdr, GPU) | /briefing (daily summary)\n"
            f"• Current default Q&A agent: {get_user_agent(uid)}",
            reply_markup=build_main_menu_keyboard(),
        )

    async def handle_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        uid = check_auth(update)
        if uid is None or update.effective_message is None:
            return
        await update.effective_message.reply_text(
            f"🎛️ Gentoo AI Hub Control Panel (Default Q&A Agent: {get_user_agent(uid)})\n"
            "Tap a button below or open the bottom-left command menu:",
            reply_markup=build_main_menu_keyboard(),
        )

    async def handle_quota(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        message = update.effective_message
        if uid is None or message is None:
            return
        provider = context.args[0] if context.args else None
        wait_msg = await message.reply_text("⏳ Fetching Magpie subscription quotas...")
        try:
            report = await asyncio.to_thread(collect_quota_report, provider)
            await wait_msg.delete()
            chunks = _split_telegram_chunks(report)
            for idx, chunk in enumerate(chunks):
                markup = build_quota_keyboard() if idx == len(chunks) - 1 else None
                await message.reply_text(chunk, reply_markup=markup)
        except Exception as exc:
            LOGGER.exception("Quota query failed")
            await wait_msg.edit_text(f"❌ Quota query failed: {exc}")

    async def handle_usage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        message = update.effective_message
        if uid is None or message is None:
            return
        period = context.args[0] if context.args else None
        report = await asyncio.to_thread(collect_usage_report, period)
        chunks = _split_telegram_chunks(report)
        for idx, chunk in enumerate(chunks):
            markup = build_usage_keyboard() if idx == len(chunks) - 1 else None
            await message.reply_text(chunk, reply_markup=markup)

    async def handle_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        uid = check_auth(update)
        if uid is None or update.effective_message is None:
            return
        report = await asyncio.to_thread(collect_system_status, get_user_agent(uid))
        await update.effective_message.reply_text(report)

    async def handle_machines(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        uid = check_auth(update)
        if uid is None or update.effective_message is None:
            return
        report = await asyncio.to_thread(collect_machines_report)
        await update.effective_message.reply_text(report)

    async def handle_briefing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        if uid is None:
            return
        prompt = os.environ.get("DAILY_BRIEFING_PROMPT", DEFAULT_DAILY_BRIEFING_PROMPT)
        await process_prompt(update, context, uid, prompt)

    async def handle_agent(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        message = update.effective_message
        if uid is None or message is None:
            return
        arg = normalize_agent_name(" ".join(context.args or []))
        if arg:
            if arg not in SUPPORTED_AGENTS:
                await message.reply_text(
                    f"❌ Unsupported agent: {arg}. Choose one of: {', '.join(SUPPORTED_AGENTS)}"
                )
                return
            user_default_agent[uid] = arg
            await message.reply_text(f"✅ Default Q&A agent switched to: {arg}")
            return

        current = get_user_agent(uid)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"{'● ' if current == name else ''}{name}",
                        callback_data=f"agentpick:{name}",
                    )
                    for name in ("claude", "claude-fable", "agy")
                ],
                [
                    InlineKeyboardButton(
                        f"{'● ' if current == name else ''}{name}",
                        callback_data=f"agentpick:{name}",
                    )
                    for name in ("codex", "gemini")
                ],
            ]
        )
        await message.reply_text(
            f"🤖 Current default Q&A agent: {current}\n"
            "Tap a button below to switch, or use /claude, /fable, /agy, /codex, /gemini for one-shot queries:",
            reply_markup=keyboard,
        )

    def make_agent_command_handler(agent_name: str):
        cmd_hint = "/fable" if agent_name == "claude-fable" else f"/{agent_name}"

        async def _handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            uid = check_auth(update)
            message = update.effective_message
            if uid is None or message is None:
                return
            raw_text = (message.text or "").strip()
            parts = raw_text.split(None, 1)
            prompt = parts[1].strip() if len(parts) > 1 else ""
            if not prompt:
                user_default_agent[uid] = agent_name
                await message.reply_text(
                    f"✅ Default Q&A agent switched to: {agent_name}\n"
                    f"(For a one-shot query, run {cmd_hint} <question>)"
                )
                return
            await process_prompt(update, context, uid, prompt, agent_override=agent_name)

        return _handler

    async def handle_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        message = update.effective_message
        if uid is None or message is None:
            return
        raw_text = (message.text or "").strip()
        parts = raw_text.split(None, 1)
        raw_args = parts[1].strip() if len(parts) > 1 else ""
        if not raw_args:
            repos = list_workspace_repos()
            catalog_text = format_repo_catalog(repos)
            machines = await asyncio.to_thread(list_herdr_machines)
            machine_names = [f"@{m['name']}" for m in machines if m.get("name")]
            machine_line = (
                f"\nFederated machines: {', '.join(machine_names)} (use `/task @imac` or `/task @laptop`)"
                if machine_names
                else ""
            )
            await send_long(
                message.reply_text,
                "📦 Sandbox Coding Task Usage:\n"
                "/task [@machine] <repo> [claude|claude-fable|agy|gemini|codex] <task description>\n"
                "Examples:\n"
                "• /task fluxo-lpr-service claude audit plate retry tests\n"
                "• /task @imac datelab_ios claude fix Xcode build warnings\n"
                "• /task @laptop epark-bff codex check api handlers\n"
                f"{machine_line}\n\n"
                f"Hub repositories ({len(repos)}):\n{catalog_text}",
            )
            return

        if raw_args.startswith("@") and len(raw_args.split()) == 1:
            try:
                target_machine = normalize_machine_name(raw_args)
            except ValueError as exc:
                await safe_reply(message, f"❌ {exc}")
                return
            if target_machine is None:
                repos = list_workspace_repos()
                await send_long(
                    message.reply_text,
                    f"📦 Repositories on @hub ({len(repos)}):\n{format_repo_catalog(repos)}",
                )
                return
            wait_msg: Any = None
            try:
                wait_msg = await safe_reply(
                    message, f"⏳ Listing Git repositories on @{target_machine}..."
                )
            except Exception:
                wait_msg = None
            try:
                repos = await asyncio.to_thread(list_remote_workspace_repos, target_machine)
                await try_delete(wait_msg)
                await send_long(
                    message.reply_text,
                    f"📦 Repositories on @{target_machine} ({len(repos)}):\n"
                    f"{format_repo_catalog(repos)}\n\n"
                    f"Usage: /task @{target_machine} <repo> [claude|agy|codex|gemini] <description>",
                )
            except ValueError as exc:
                if wait_msg is not None:
                    try:
                        await safe_edit(wait_msg, f"❌ {exc}")
                        return
                    except Exception:
                        pass
                await safe_reply(message, f"❌ {exc}")
            return

        try:
            req = parse_task_command_args(raw_args, default_agent=get_user_agent(uid))
        except ValueError as exc:
            await message.reply_text(f"❌ {exc}")
            return
        await propose_or_start_task(update, context, uid, req)

    async def handle_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        uid = check_auth(update)
        if uid is None or update.effective_message is None:
            return
        report = await asyncio.to_thread(list_active_tasks_report)
        await send_long(update.effective_message.reply_text, report)

    async def handle_peek(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        message = update.effective_message
        if uid is None or message is None:
            return
        if not context.args:
            await message.reply_text("Usage: /peek <task_id or Herdr terminal>")
            return
        _, _, term_name, _ = await asyncio.to_thread(find_task_context, context.args[0])
        screen = await asyncio.to_thread(read_herdr_screen, term_name, 50)
        await send_long(message.reply_text, f"🖥️ Terminal `{term_name}` screen:\n{screen}")

    async def handle_send(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        message = update.effective_message
        chat = update.effective_chat
        if uid is None or message is None or chat is None:
            return
        raw_text = (message.text or "").strip()
        parts = raw_text.split(None, 2)
        if len(parts) < 3:
            await message.reply_text("Usage: /send <task_id or Herdr terminal> <message>")
            return
        target, follow_up = parts[1], parts[2].strip()
        hc_bin = shutil.which("hc")
        if not hc_bin:
            await message.reply_text("❌ hc (herdr-core) command not found.")
            return
        repo_ref, task_id, term_name, machine = await asyncio.to_thread(find_task_context, target)
        res = await asyncio.to_thread(
            subprocess.run,
            [hc_bin, "send", term_name, follow_up],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            await message.reply_text(f"❌ Failed to send to terminal {term_name}: {err[:400]}")
            return
        if repo_ref is not None:
            schedule_task_monitor(
                context.bot,
                chat.id,
                {
                    "task_id": task_id,
                    "terminal": term_name,
                    "repo": repo_ref,
                    "repo_name": Path(repo_ref).name,
                    "machine": machine or "",
                    "agent": "sandbox",
                },
            )
        await message.reply_text(
            f"📨 Sent follow-up instructions to `{term_name}`. You will be notified when it finishes."
        )

    async def handle_diff(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        message = update.effective_message
        if uid is None or message is None:
            return
        args = context.args or []
        if not args:
            await message.reply_text(
                "Usage: /diff <task_id> or /diff [@machine] <repo> <task_id>"
            )
            return
        machine: str | None = None
        if args[0].startswith("@") and len(args) >= 3:
            try:
                machine = normalize_machine_name(args[0])
                repo_ref, repo_name = await asyncio.to_thread(
                    resolve_remote_workspace_repo, machine or "hub", args[1]
                )
            except ValueError as exc:
                await message.reply_text(f"❌ {exc}")
                return
            task_id = args[2].strip()
        elif len(args) >= 2:
            try:
                local_path = resolve_workspace_repo(args[0])
            except ValueError as exc:
                await message.reply_text(f"❌ {exc}")
                return
            repo_ref, repo_name = (str(local_path), local_path.name)
            task_id = args[1].strip()
        else:
            repo_ref, task_id, _, machine = await asyncio.to_thread(find_task_context, args[0])
            if repo_ref is None:
                await message.reply_text(
                    f"❌ Could not locate repository for task {args[0]!r}. "
                    "Use: /diff [@machine] <repo> <task_id>"
                )
                return
            repo_name = Path(repo_ref).name
        diff_text = await asyncio.to_thread(read_task_diff, repo_ref, task_id, machine=machine)
        mach_prefix = f"@{machine} / " if machine else ""
        await send_long(message.reply_text, f"📄 {mach_prefix}{repo_name} / {task_id}:\n{diff_text}")

    async def prompt_clean_confirmation(
        reply_fn: Any,
        user_id: int,
        target: str,
    ) -> None:
        repo_ref, task_id, term_name, machine = await asyncio.to_thread(find_task_context, target)
        if repo_ref is None:
            await reply_fn(f"❌ Could not find worktree or repository for task {target!r}.")
            return
        repo_name = Path(repo_ref).name
        action = pending.create(
            user_id=user_id,
            prompt=f"clean {repo_name}/{task_id}",
            reasons=("clean_sandbox",),
            kind="clean_task",
            metadata={
                "repo": repo_ref,
                "repo_name": repo_name,
                "task_id": task_id,
                "terminal": term_name,
                "machine": machine or "",
            },
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🧹 Remove Sandbox (Keep Branch)",
                        callback_data=f"cleanrun:{action.token}:keep",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "🗑️ Delete Sandbox & Branch",
                        callback_data=f"cleanrun:{action.token}:delete",
                    ),
                    InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{action.token}"),
                ],
            ]
        )
        machine_label = f"@{machine}" if machine else "@hub"
        await reply_fn(
            "🧹 Confirm sandbox cleanup?\n"
            f"• Machine: {machine_label}\n"
            f"• Repo: {repo_name}\n"
            f"• Task: {task_id} (terminal: {term_name})\n"
            f"• Branch: ai/{task_id}",
            reply_markup=keyboard,
        )

    async def handle_clean(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        message = update.effective_message
        if uid is None or message is None:
            return
        if not context.args:
            await message.reply_text("Usage: /clean <task_id>")
            return
        await prompt_clean_confirmation(message.reply_text, uid, context.args[0])

    async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        if uid is None or update.effective_message is None or not update.effective_message.text:
            return
        await process_prompt(update, context, uid, update.effective_message.text.strip())

    async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        message = update.effective_message
        if uid is None or message is None:
            return
        media = message.voice or message.audio
        if media is None:
            return
        note = await message.reply_text("🎙️ Transcribing voice on local RTX 3070...")
        try:
            tg_file = await media.get_file()
            with tempfile.TemporaryDirectory(prefix="ai-voice-") as tmpdir:
                os.chmod(tmpdir, 0o700)
                audio_path = Path(tmpdir) / "input.ogg"
                await tg_file.download_to_drive(custom_path=str(audio_path))
                os.chmod(audio_path, 0o600)
                result = await asyncio.to_thread(transcriber.transcribe, audio_path)
            transcript = result.get("text", "").strip()
            if not transcript:
                await note.edit_text("🎙️ No clear speech detected.")
                return
            await note.edit_text(
                f"🎙️ Transcript ({result['device']}/{result['elapsed_sec']}s):\n{transcript}"
            )
        except Exception as exc:
            LOGGER.exception("Whisper transcription failed")
            await note.edit_text(f"❌ Voice transcription failed: {exc}")
            return
        await process_prompt(update, context, uid, transcript)

    async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        uid = check_auth(update)
        query = update.callback_query
        if uid is None or query is None or not query.data:
            return
        try:
            await retry_telegram_call(lambda: query.answer(), attempts=2, base_delay=0.5)
        except Exception:
            LOGGER.debug("Callback query.answer failed; continuing callback handling", exc_info=True)
        if ":" not in query.data:
            return
        verb, payload = query.data.split(":", 1)

        if verb == "menucmd":
            if not query.message:
                return
            if payload == "quota":
                wait_msg = await query.message.reply_text("⏳ Fetching Magpie subscription quotas...")
                try:
                    report = await asyncio.to_thread(collect_quota_report, None)
                    await wait_msg.delete()
                    chunks = _split_telegram_chunks(report)
                    for idx, chunk in enumerate(chunks):
                        markup = build_quota_keyboard() if idx == len(chunks) - 1 else None
                        await query.message.reply_text(chunk, reply_markup=markup)
                except Exception as exc:
                    LOGGER.exception("Menu quota query failed")
                    await wait_msg.edit_text(f"❌ Quota query failed: {exc}")
                return
            if payload in ("usage", "usage30d"):
                period = "30d" if payload == "usage30d" else None
                report = await asyncio.to_thread(collect_usage_report, period)
                chunks = _split_telegram_chunks(report)
                for idx, chunk in enumerate(chunks):
                    markup = build_usage_keyboard() if idx == len(chunks) - 1 else None
                    await query.message.reply_text(chunk, reply_markup=markup)
                return
            if payload == "agent":
                current = get_user_agent(uid)
                keyboard = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                f"{'● ' if current == name else ''}{name}",
                                callback_data=f"agentpick:{name}",
                            )
                            for name in ("claude", "claude-fable", "agy")
                        ],
                        [
                            InlineKeyboardButton(
                                f"{'● ' if current == name else ''}{name}",
                                callback_data=f"agentpick:{name}",
                            )
                            for name in ("codex", "gemini")
                        ],
                    ]
                )
                await query.message.reply_text(
                    f"🤖 Current default Q&A agent: {current}\nTap below to switch:",
                    reply_markup=keyboard,
                )
                return
            if payload == "tasks":
                report = await asyncio.to_thread(list_active_tasks_report)
                await send_long(query.message.reply_text, report)
                return
            if payload == "status":
                report = await asyncio.to_thread(collect_system_status, get_user_agent(uid))
                await query.message.reply_text(report)
                return
            if payload == "machines":
                report = await asyncio.to_thread(collect_machines_report)
                await query.message.reply_text(report)
                return
            if payload == "briefing":
                prompt = os.environ.get("DAILY_BRIEFING_PROMPT", DEFAULT_DAILY_BRIEFING_PROMPT)
                await process_prompt(update, context, uid, prompt)
                return
            return

        if verb == "agentpick":
            picked = normalize_agent_name(payload)
            if picked in SUPPORTED_AGENTS:
                user_default_agent[uid] = picked
                await query.edit_message_text(f"✅ Default Q&A agent switched to: {picked}")
            return

        if verb == "taskpeek":
            screen = await asyncio.to_thread(read_herdr_screen, payload, 50)
            if query.message:
                await send_long(query.message.reply_text, f"🖥️ Terminal `{payload}` screen:\n{screen}")
            return

        if verb == "taskdiff":
            repo_ref, task_id, _, machine = await asyncio.to_thread(find_task_context, payload)
            if query.message:
                if repo_ref is None:
                    await query.message.reply_text(
                        f"❌ Could not locate repository metadata for task {payload}."
                    )
                else:
                    diff_text = await asyncio.to_thread(
                        read_task_diff, repo_ref, task_id, machine=machine
                    )
                    mach_prefix = f"@{machine} / " if machine else ""
                    await send_long(
                        query.message.reply_text,
                        f"📄 {mach_prefix}{Path(repo_ref).name} / {task_id}:\n{diff_text}",
                    )
            return

        if verb == "taskclean":
            if query.message:
                await prompt_clean_confirmation(query.message.reply_text, uid, payload)
            return

        if verb == "cleanrun":
            if ":" not in payload:
                return
            action_token, mode = payload.rsplit(":", 1)
            action = pending.consume(action_token, uid)
            if action is None or action.kind != "clean_task" or not action.metadata:
                await query.edit_message_text(
                    "⌛ This cleanup confirmation has expired or is unauthorized."
                )
                return
            delete_branch = mode == "delete"
            machine = normalize_machine_name(action.metadata.get("machine"))
            try:
                out = await asyncio.to_thread(
                    clean_sandbox_task,
                    action.metadata["repo"],
                    action.metadata["task_id"],
                    delete_branch=delete_branch,
                    machine=machine,
                )
                suffix = " (branch deleted)" if delete_branch else " (local branch preserved)"
                await query.edit_message_text(f"✅ {out}{suffix}")
            except Exception as exc:
                LOGGER.exception("Failed to clean sandbox task")
                await query.edit_message_text(f"❌ Cleanup failed: {exc}")
            return

        if verb == "cancel":
            if pending.cancel(payload, uid):
                await query.edit_message_text("❎ Action cancelled.")
            else:
                await query.edit_message_text("⌛ This confirmation request has expired or was already handled.")
            return

        if verb == "confirm":
            action = pending.consume(payload, uid)
            if action is None:
                await retry_telegram_call(
                    lambda: query.edit_message_text(
                        "⌛ This confirmation request has expired or is unauthorized."
                    )
                )
                return
            if action.kind == "sandbox_task" and action.metadata:
                repo_ref = action.metadata["repo"]
                task_id = action.metadata["task_id"]
                agent = action.agent or "claude"
                machine = normalize_machine_name(action.metadata.get("machine"))
                machine_label = f"@{machine}" if machine else "@hub"
                chat_id = query.message.chat_id if query.message else uid
                try:
                    await retry_telegram_call(
                        lambda: query.edit_message_text(
                            f"🚀 Launching sandbox task on {machine_label}: "
                            f"{action.metadata['repo_name']} ({agent})..."
                        )
                    )
                except Exception as exc:
                    LOGGER.warning("Failed to update launch confirmation message (%s); launching anyway", exc)
                try:
                    reply_fn = (
                        query.message.reply_text
                        if query.message
                        else (lambda txt: context.bot.send_message(chat_id=chat_id, text=txt))
                    )
                    await launch_sandbox_task_now(
                        context.bot,
                        chat_id,
                        reply_fn,
                        repo_ref,
                        task_id,
                        agent,
                        action.prompt,
                        machine=machine,
                    )
                except Exception as exc:
                    LOGGER.exception("Confirmed sandbox task launch failed")
                    if query.message:
                        await safe_reply(query.message, f"❌ Launch failed: {exc}")
                return

            chosen_agent = action.agent or get_user_agent(uid)
            try:
                await retry_telegram_call(
                    lambda: query.edit_message_text(
                        f"⚙️ [{chosen_agent}] Confirmed. Running:\n{action.prompt[:400]}"
                    )
                )
            except Exception as exc:
                LOGGER.warning("Failed to update confirmation message (%s); running anyway", exc)
            try:
                answer = await asyncio.to_thread(
                    run_assistant_query,
                    action.prompt,
                    allow_high_risk=True,
                    backend_override=chosen_agent,
                )
                if query.message:
                    await send_long(query.message.reply_text, f"[{chosen_agent}]\n{answer}")
            except Exception as exc:
                LOGGER.exception("Confirmed high-risk action failed")
                if query.message:
                    await safe_reply(query.message, f"❌ [{chosen_agent}] Execution failed: {exc}")

    async def handle_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        err = context.error
        if update is None and err is not None and _is_transient_telegram_error(err):
            LOGGER.warning("Transient Telegram polling error (%s): %s", type(err).__name__, err)
            return
        LOGGER.error("Unhandled Telegram update error", exc_info=err)
        if isinstance(update, Update) and update.effective_message is not None:
            uid = update.effective_user.id if update.effective_user else None
            if is_authorized_user(uid, allowed_ids):
                try:
                    await retry_telegram_call(
                        lambda: update.effective_message.reply_text(
                            f"⚠️ Telegram request error: {err}"
                        ),
                        attempts=2,
                        base_delay=1.0,
                    )
                except Exception:
                    LOGGER.debug("Failed to notify user after unhandled error", exc_info=True)

    async def _post_init(application: Application) -> None:
        try:
            commands = [BotCommand(cmd, desc) for cmd, desc in BOT_COMMANDS]
            await retry_telegram_call(lambda: application.bot.set_my_commands(commands))
            await retry_telegram_call(
                lambda: application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
            )
            LOGGER.info("Registered %d Telegram bot menu commands", len(commands))
        except Exception as exc:
            LOGGER.warning("Failed to register Telegram bot menu commands: %s", exc)

    app = (
        Application.builder()
        .token(token)
        .request(build_telegram_request(read_timeout=30.0))
        .get_updates_request(build_telegram_request(read_timeout=35.0))
        .concurrent_updates(True)
        .post_init(_post_init)
        .build()
    )
    app.add_error_handler(handle_error)
    app.add_handler(CommandHandler(["start", "help"], handle_start))
    app.add_handler(CommandHandler("menu", handle_menu))
    app.add_handler(CommandHandler("quota", handle_quota))
    app.add_handler(CommandHandler("usage", handle_usage))
    app.add_handler(CommandHandler("status", handle_status))
    app.add_handler(CommandHandler("machines", handle_machines))
    app.add_handler(CommandHandler("briefing", handle_briefing))
    app.add_handler(CommandHandler("agent", handle_agent))
    app.add_handler(CommandHandler("claude", make_agent_command_handler("claude")))
    app.add_handler(
        CommandHandler(
            ["fable", "claude_fable", "claude_fabel"],
            make_agent_command_handler("claude-fable"),
        )
    )
    app.add_handler(CommandHandler("agy", make_agent_command_handler("agy")))
    app.add_handler(CommandHandler("gemini", make_agent_command_handler("gemini")))
    app.add_handler(CommandHandler("codex", make_agent_command_handler("codex")))
    app.add_handler(CommandHandler("task", handle_task))
    app.add_handler(CommandHandler("tasks", handle_tasks))
    app.add_handler(CommandHandler("peek", handle_peek))
    app.add_handler(CommandHandler("send", handle_send))
    app.add_handler(CommandHandler("diff", handle_diff))
    app.add_handler(CommandHandler("clean", handle_clean))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    briefing_hhmm = os.environ.get("DAILY_BRIEFING_HHMM", "").strip()
    if briefing_hhmm and app.job_queue is not None:
        hour_s, min_s = briefing_hhmm.split(":", 1)
        tz = ZoneInfo(os.environ.get("DAILY_BRIEFING_TZ", "Asia/Taipei"))

        async def scheduled_briefing(context: ContextTypes.DEFAULT_TYPE) -> None:
            prompt = os.environ.get("DAILY_BRIEFING_PROMPT", DEFAULT_DAILY_BRIEFING_PROMPT)
            try:
                answer = await asyncio.to_thread(run_assistant_query, prompt, allow_high_risk=False)
            except Exception as exc:
                answer = f"❌ Daily briefing failed: {exc}"
            for target_uid in allowed_ids:
                for chunk in _split_telegram_chunks(f"🌅 Daily Briefing:\n{answer}"):
                    await context.bot.send_message(chat_id=target_uid, text=chunk)

        app.job_queue.run_daily(
            scheduled_briefing,
            time=dt_time(hour=int(hour_s), minute=int(min_s), tzinfo=tz),
            name="daily-briefing",
        )
        LOGGER.info("Scheduled daily briefing at %s (%s)", briefing_hhmm, tz)

    LOGGER.info("Starting Telegram assistant bot for %d whitelisted user(s)", len(allowed_ids))
    app.run_polling(drop_pending_updates=True, bootstrap_retries=-1, timeout=20)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-assistant",
        description="Telegram daily assistant & sandbox dispatcher with RTX 3070 faster-whisper.",
    )
    parser.add_argument(
        "--self-test-whisper",
        metavar="AUDIO_PATH",
        help="Load faster-whisper on the configured device and transcribe AUDIO_PATH as JSON.",
    )
    parser.add_argument(
        "--herdr-agy-runner",
        nargs=2,
        metavar=("REQ_JSON", "RESP_TXT"),
        help="Internal runner: stream agy JSON events inside Herdr with OSC 7501 status.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = build_parser().parse_args(argv)
    if args.herdr_agy_runner:
        return run_agy_stream_runner(Path(args.herdr_agy_runner[0]), Path(args.herdr_agy_runner[1]))
    if args.self_test_whisper:
        transcriber = WhisperTranscriber(
            model_name=os.environ.get("WHISPER_MODEL", "turbo"),
            device=os.environ.get("WHISPER_DEVICE", "cuda"),
            compute_type=os.environ.get("WHISPER_COMPUTE_TYPE", "float16"),
        )
        result = transcriber.transcribe(Path(args.self_test_whisper))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    return run_bot()


if __name__ == "__main__":
    raise SystemExit(main())
