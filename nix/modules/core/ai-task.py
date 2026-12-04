#!/usr/bin/env python3
"""Manage isolated AI coding tasks locally or across federated Herdr machines."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

DEFAULT_WORKTREE_ROOT = Path("/tmp/ai-worktrees")
DEFAULT_SANDBOX_HOME_ROOT = Path("/tmp/ai-homes")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
MACHINE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
FABLE_ALIASES: tuple[str, ...] = (
    "claude-fable",
    "claude-fabel",
    "claudefable",
    "claudefabel",
    "claude_fable",
    "claude_fabel",
    "fable",
)
REMOTE_PATH_EXPORT = (
    'export PATH="$HOME/.local/bin:$HOME/.bun/bin:$HOME/.nix-profile/bin:'
    '$HOME/.local/share/mise/shims:$HOME/.cargo/bin:/usr/local/bin:/opt/homebrew/bin:'
    '/usr/bin:/bin:/usr/sbin:/sbin:$PATH"'
)


def validate_task_id(task_id: str) -> str:
    if not TASK_ID_RE.match(task_id):
        raise ValueError(
            f"Invalid task_id {task_id!r}: only letters, digits, '.', '_' and '-' are allowed."
        )
    return task_id


def normalize_machine(machine: str | None) -> str | None:
    if not machine:
        return None
    cleaned = machine.strip().lstrip("@").lower()
    if not cleaned or cleaned in ("local", "hub", "desktop", "localhost"):
        return None
    if not MACHINE_NAME_RE.match(cleaned):
        raise ValueError(f"Invalid machine name {machine!r}")
    return cleaned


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
REMOTE_RESOLVE_REPO_SH = r"""
if [ -d "$REPO_ARG" ]; then
  CANDIDATE="$REPO_ARG"
elif [ -d "$HOME/workspace/$REPO_ARG" ] && [ -e "$HOME/workspace/$REPO_ARG/.git" ]; then
  CANDIDATE="$HOME/workspace/$REPO_ARG"
else
  WS="$HOME/workspace"
  LOWER_ARG=$(printf '%s' "$REPO_ARG" | tr '[:upper:]' '[:lower:]')
  CANDIDATE=""
  MATCHES=""
  COUNT=0
  if [ -d "$WS" ]; then
    while IFS= read -r gitdir; do
      [ -z "$gitdir" ] && continue
      dir="${gitdir%/.git}"
      rel="${dir#"$WS"/}"
      bn="$(basename "$dir")"
      lrel="$(printf '%s' "$rel" | tr '[:upper:]' '[:lower:]')"
      lbn="$(printf '%s' "$bn" | tr '[:upper:]' '[:lower:]')"
      if [ "$lrel" = "$LOWER_ARG" ]; then
        CANDIDATE="$dir"
        COUNT=1
        break
      fi
      if [ "$lbn" = "$LOWER_ARG" ]; then
        CANDIDATE="$dir"
        MATCHES="${MATCHES:+$MATCHES, }$rel"
        COUNT=$((COUNT + 1))
      fi
    done < <(find "$WS" -maxdepth 5 \
      \( -name '.*' ! -name '.git' -o -name node_modules -o -name vendor -o -name Pods -o -name DerivedData -o -name target -o -name dist -o -name build -o -name copilot-worktrees \) -prune \
      -o -name .git -type d -print -prune 2>/dev/null)
  fi
  if [ "$COUNT" -gt 1 ]; then
    echo "Ambiguous repository '$REPO_ARG' on remote host; specify relative path: $MATCHES" >&2
    exit 1
  elif [ -z "$CANDIDATE" ]; then
    echo "Repository not found on remote host: $REPO_ARG" >&2
    exit 1
  fi
fi
"""


def _search_workspace_repo(repo_arg: str, max_depth: int = 4) -> Path | None:
    cleaned = repo_arg.strip().rstrip("/")
    if not cleaned or cleaned.startswith("/") or ".." in cleaned.split("/"):
        return None
    raw_roots = os.environ.get("AI_WORKSPACE_ROOT", str(Path.home() / "workspace"))
    roots = [Path(p.strip()).expanduser().resolve() for p in raw_roots.split(os.pathsep) if p.strip()]
    catalog: list[tuple[str, Path]] = []

    def _walk(root: Path, cur: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith(".") or entry.name in SKIP_SCAN_DIRS:
                continue
            try:
                if not entry.is_dir():
                    continue
                resolved = entry.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                continue
            if (resolved / ".git").is_dir():
                catalog.append((resolved.relative_to(root).as_posix(), resolved))
                continue
            if depth < max_depth:
                _walk(root, resolved, depth + 1)

    for root in roots:
        if root.is_dir():
            _walk(root, root, 1)

    lowered = cleaned.lower()
    for rel, path in catalog:
        if rel == cleaned or rel.lower() == lowered:
            return path
    if "/" not in cleaned:
        matches = [(rel, path) for rel, path in catalog if rel.rsplit("/", 1)[-1].lower() == lowered]
        if len(matches) == 1:
            return matches[0][1]
        if len(matches) > 1:
            opts = ", ".join(rel for rel, _ in matches)
            raise ValueError(f"Ambiguous repository {cleaned!r}; specify relative path: {opts}")
    return None


def resolve_main_repo(repo_path: Path) -> Path:
    resolved = repo_path.expanduser().resolve()
    if not resolved.is_dir():
        found = _search_workspace_repo(str(repo_path))
        if found is None:
            raise ValueError(f"Repository path is not a directory: {resolved}")
        resolved = found
    common_dir = subprocess.check_output(
        ["git", "-C", str(resolved), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        text=True,
    ).strip()
    git_common = Path(common_dir)
    if git_common.name == ".git":
        return git_common.parent
    top = subprocess.check_output(
        ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
        text=True,
    ).strip()
    return Path(top).resolve()


def worktree_dir_for(repo_root: Path, task_id: str, worktree_root: Path) -> Path:
    return worktree_root.expanduser().resolve() / f"{repo_root.name}-{task_id}"


def branch_name_for(task_id: str) -> str:
    return f"ai/{task_id}"


def terminal_name_for(task_id: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", task_id.lower()).strip("-") or "task"
    return f"ai-{slug}"[:32].rstrip("-")


def find_task_worktree(
    task_id: str, worktree_root: Path = DEFAULT_WORKTREE_ROOT
) -> tuple[Path, Path] | None:
    root = worktree_root.expanduser()
    if not root.is_dir():
        return None
    suffix = f"-{task_id}"
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and entry.name.endswith(suffix):
            try:
                repo_root = resolve_main_repo(entry)
                return (repo_root, entry.resolve())
            except (ValueError, subprocess.CalledProcessError):
                continue
    return None


def normalize_agent_name(agent: str) -> str:
    cleaned = agent.strip().lower()
    if cleaned in FABLE_ALIASES:
        return "claude-fable"
    return cleaned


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


def read_local_quota_snapshot(quotas_path: Path | None = None) -> dict[str, float]:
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


def resolve_task_agent_with_failover(
    requested_agent: str,
    *,
    quota_snapshot: dict[str, float] | None = None,
    agy_available: bool | None = None,
) -> tuple[str, str | None]:
    """Resolve effective agent following the quota-aware failover chain.

    Default `claude`: claude (opus-5-5) -> agy -> codex (gpt-6.2-sol)
    Explicit `claude-fable`: claude-fable -> claude (opus-5-5) -> agy -> codex (gpt-6.2-sol)
    """
    req = normalize_agent_name(requested_agent)
    if req not in ("claude", "claude-fable"):
        return (req, None)

    snap = read_local_quota_snapshot() if quota_snapshot is None else quota_snapshot
    has_agy = (shutil.which("agy") is not None) if agy_available is None else agy_available
    c5 = snap.get("claude_5h_used")
    c7 = snap.get("claude_7d_used")
    cf = snap.get("claude_fable_used")

    general_reason: str | None = None
    if c5 is not None and c5 >= 100.0:
        general_reason = f"Claude 5h quota exhausted ({c5:.0f}%)"
    elif c7 is not None and c7 >= 100.0:
        general_reason = f"Claude 7d quota exhausted ({c7:.0f}%)"

    if req == "claude":
        if general_reason is None:
            return ("claude", None)
        if has_agy:
            return ("agy", f"{general_reason}; failing over claude -> agy")
        return ("codex", f"{general_reason} and agy unavailable; failing over claude -> codex")

    if general_reason is None:
        if cf is not None and cf >= 100.0:
            return (
                "claude",
                f"Claude Fable 7d quota exhausted ({cf:.0f}%); failing over claude-fable -> claude (opus-5-5)",
            )
        return ("claude-fable", None)
    if has_agy:
        return ("agy", f"{general_reason}; failing over claude-fable -> agy")
    return ("codex", f"{general_reason} and agy unavailable; failing over claude-fable -> codex")


def agent_command(agent: str, prompt: str | None, *, remote: bool = False) -> list[str]:
    norm = normalize_agent_name(agent)
    if norm == "claude":
        cmd = ["claude", "--dangerously-skip-permissions"]
        if prompt:
            cmd.append(prompt)
        return cmd
    if norm == "claude-fable":
        model = "hub/group/claude-fable" if remote else "group/claude-fable"
        cmd = ["claude", "--model", model, "--dangerously-skip-permissions"]
        if prompt:
            cmd.append(prompt)
        return cmd
    if norm == "agy":
        # Official Antigravity CLI uses direct 1st-party Google auth + built-in --sandbox.
        cmd = ["agy", "--sandbox", "--dangerously-skip-permissions"]
        if prompt:
            cmd.extend(["-i", prompt])
        return cmd
    if norm == "gemini":
        cmd = ["gemini", "--yolo"]
        if prompt:
            cmd.extend(["-i", prompt])
        return cmd
    if norm == "codex":
        # Codex inside herdr-core MUST use --no-daemon so commands stay tracked inside hc.
        cmd = ["codex", "--no-daemon", "--dangerously-bypass-approvals-and-sandbox"]
        if prompt:
            cmd.append(prompt)
        return cmd
    raise ValueError(f"Unsupported agent: {agent}")


def ensure_worktree(repo_root: Path, task_id: str, worktree_root: Path, base: str | None) -> Path:
    worktree_root.mkdir(parents=True, exist_ok=True)
    wt = worktree_dir_for(repo_root, task_id, worktree_root)
    if wt.exists():
        return wt

    branch = branch_name_for(task_id)
    branch_exists = (
        subprocess.run(
            ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            check=False,
        ).returncode
        == 0
    )
    if branch_exists:
        subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", str(wt), branch],
            check=True,
        )
    else:
        cmd = ["git", "-C", str(repo_root), "worktree", "add", "-b", branch, str(wt)]
        if base:
            cmd.append(base)
        subprocess.run(cmd, check=True)
    return wt


def _require_hc() -> str:
    hc_bin = shutil.which("hc")
    if not hc_bin:
        raise ValueError("'hc' (herdr-core) not found in PATH.")
    return hc_bin


def _hc_exec_remote(
    machine: str,
    script: str,
    *,
    check: bool = True,
    timeout: int = 60,
) -> subprocess.CompletedProcess[str]:
    hc_bin = _require_hc()
    full_script = f"set -euo pipefail\n{REMOTE_PATH_EXPORT}\n{script}"
    try:
        proc = subprocess.run(
            [hc_bin, "exec", "--on", machine, f"bash -lc {shlex.quote(full_script)}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Remote command on '{machine}' timed out after {timeout}s.") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ValueError(f"Remote command on '{machine}' failed: {detail[:500]}")
    return proc


def _remote_prepare_worktree(
    machine: str,
    repo_arg: str,
    task_id: str,
    worktree_root: str,
    base: str | None,
) -> dict[str, str]:
    branch = branch_name_for(task_id)
    base_q = shlex.quote(base) if base else "''"
    script = f"""
REPO_ARG={shlex.quote(repo_arg)}
TASK_ID={shlex.quote(task_id)}
BRANCH={shlex.quote(branch)}
WT_ROOT={shlex.quote(worktree_root)}
BASE_REF={base_q}
{REMOTE_RESOLVE_REPO_SH}

COMMON_DIR=$(git -C "$CANDIDATE" rev-parse --path-format=absolute --git-common-dir)
if [ "$(basename "$COMMON_DIR")" = ".git" ]; then
  REPO_ROOT=$(dirname "$COMMON_DIR")
else
  REPO_ROOT=$(git -C "$CANDIDATE" rev-parse --show-toplevel)
fi
REPO_ROOT=$(cd "$REPO_ROOT" && pwd -P)
REPO_NAME=$(basename "$REPO_ROOT")

mkdir -p "$WT_ROOT"
WT_ROOT_REAL=$(cd "$WT_ROOT" && pwd -P)
WT_DIR="$WT_ROOT_REAL/$REPO_NAME-$TASK_ID"

if [ ! -d "$WT_DIR" ]; then
  if git -C "$REPO_ROOT" show-ref --verify --quiet "refs/heads/$BRANCH"; then
    git -C "$REPO_ROOT" worktree add "$WT_DIR" "$BRANCH" >/dev/null
  elif [ -n "$BASE_REF" ]; then
    git -C "$REPO_ROOT" worktree add -b "$BRANCH" "$WT_DIR" "$BASE_REF" >/dev/null
  else
    git -C "$REPO_ROOT" worktree add -b "$BRANCH" "$WT_DIR" >/dev/null
  fi
fi

SANDBOX_BIN=""
for cand in "$HOME/.local/bin/ai-sandbox" "$HOME/.nix-profile/bin/ai-sandbox" "$HOME/bin/ai-sandbox.sh"; do
  if [ -x "$cand" ]; then
    SANDBOX_BIN="$cand"
    break
  fi
done

AGY_BIN=""
for cand in "$HOME/.local/bin/agy" "$HOME/.nix-profile/bin/agy" "/usr/local/bin/agy" "/opt/homebrew/bin/agy"; do
  if [ -x "$cand" ]; then
    AGY_BIN="$cand"
    break
  fi
done

printf '{{"repo":"%s","repo_name":"%s","worktree":"%s","sandbox_bin":"%s","agy_bin":"%s"}}\n' \
  "$REPO_ROOT" "$REPO_NAME" "$WT_DIR" "$SANDBOX_BIN" "$AGY_BIN"
"""
    proc = _hc_exec_remote(machine, script)
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    for line in reversed(lines):
        try:
            data = json.loads(line)
            if isinstance(data, dict) and "worktree" in data:
                return {str(k): str(v) for k, v in data.items()}
        except json.JSONDecodeError:
            continue
    raise ValueError(f"Failed to parse remote worktree JSON from {machine}: {proc.stdout[:300]}")


def _cmd_start_remote(args: argparse.Namespace, machine: str, task_id: str) -> int:
    hc_bin = _require_hc()
    meta = _remote_prepare_worktree(machine, args.repo, task_id, args.worktree_root, args.base)
    repo_root = meta["repo"]
    repo_name = meta["repo_name"]
    wt = meta["worktree"]
    term_name = terminal_name_for(task_id)

    requested_agent = normalize_agent_name(args.agent)
    effective_agent, failover_reason = resolve_task_agent_with_failover(
        requested_agent,
        agy_available=bool(meta.get("agy_bin")),
    )

    if effective_agent == "agy":
        agy_args = agent_command(effective_agent, args.prompt, remote=True)
        agy_bin = meta.get("agy_bin", "")
        isolation = "git-worktree+agy-sandbox"
        if agy_bin:
            # Invoke agy directly so Herdr displays AGENT=agy and tracks native OSC 7501 status.
            remote_argv = [agy_bin, *agy_args[1:]]
        else:
            quoted_cmd = " ".join(shlex.quote(p) for p in agy_args)
            remote_argv = ["bash", "-lc", f"{REMOTE_PATH_EXPORT}; exec {quoted_cmd}"]
    else:
        sandbox_bin = meta.get("sandbox_bin") or "$HOME/.local/bin/ai-sandbox"
        inner_parts = [
            sandbox_bin,
            repo_root,
            wt,
            *agent_command(effective_agent, args.prompt, remote=True),
        ]
        isolation = "remote-sandbox+git-worktree"
        quoted_cmd = " ".join(shlex.quote(p) for p in inner_parts)
        remote_argv = ["bash", "-lc", f"{REMOTE_PATH_EXPORT}; exec {quoted_cmd}"]

    hc_cmd = [
        hc_bin,
        "run",
        "--on",
        machine,
        "--bg",
        "--keep",
        "--no-parent",
        "--name",
        term_name,
        "--cwd",
        wt,
        "--label",
        f"machine={machine}",
        "--label",
        f"repo={repo_name}",
        "--label",
        f"repo_path={repo_root}",
        "--label",
        f"task={task_id}",
        "--label",
        f"agent={effective_agent}",
        "--label",
        f"worktree={wt}",
        "--",
        *remote_argv,
    ]
    subprocess.run(hc_cmd, check=True)
    full_term = f"{machine}/{term_name}"
    payload = {
        "task_id": task_id,
        "machine": machine,
        "terminal": full_term,
        "repo": repo_root,
        "repo_name": repo_name,
        "worktree": wt,
        "branch": branch_name_for(task_id),
        "agent": effective_agent,
        "requested_agent": requested_agent,
        "isolation": isolation,
    }
    if failover_reason:
        payload["failover_reason"] = failover_reason
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"Started remote sandbox task '{full_term}'")
        print(f"  machine:  {machine}")
        print(f"  repo:     {repo_root}")
        print(f"  worktree: {wt}")
        print(f"  branch:   {payload['branch']}")
        print(f"  agent:    {effective_agent}")
        if failover_reason:
            print(f"  failover: {failover_reason}")
        print(f"  attach:   hc attach {full_term}")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    task_id = validate_task_id(args.task_id)
    machine = normalize_machine(getattr(args, "on", None))
    if machine is not None:
        return _cmd_start_remote(args, machine, task_id)

    repo_root = resolve_main_repo(Path(args.repo))
    wt = ensure_worktree(repo_root, task_id, Path(args.worktree_root), args.base)

    requested_agent = normalize_agent_name(args.agent)
    effective_agent, failover_reason = resolve_task_agent_with_failover(requested_agent)

    if effective_agent == "agy":
        # Dual-track: run official agy directly inside the isolated worktree with its built-in --sandbox.
        inner_cmd = agent_command(effective_agent, args.prompt, remote=False)
        isolation = "git-worktree+agy-sandbox"
    else:
        sandbox_bin = shutil.which("ai-sandbox") or str(Path.home() / "bin" / "ai-sandbox.sh")
        inner_cmd = [
            sandbox_bin,
            str(repo_root),
            str(wt),
            *agent_command(effective_agent, args.prompt, remote=False),
        ]
        isolation = "bwrap+git-worktree"

    if args.foreground:
        return subprocess.run(inner_cmd, cwd=wt, check=False).returncode

    hc_bin = shutil.which("hc")
    if not hc_bin:
        print("ai-task: 'hc' (herdr-core) not found; use --foreground to run directly.", file=sys.stderr)
        return 127

    term_name = terminal_name_for(task_id)
    hc_cmd = [
        hc_bin,
        "run",
        "--bg",
        "--keep",
        "--no-parent",
        "--name",
        term_name,
        "--cwd",
        str(wt),
        "--label",
        "machine=hub",
        "--label",
        f"repo={repo_root.name}",
        "--label",
        f"repo_path={repo_root}",
        "--label",
        f"task={task_id}",
        "--label",
        f"agent={effective_agent}",
        "--label",
        f"worktree={wt}",
        "--",
        *inner_cmd,
    ]
    subprocess.run(hc_cmd, check=True)
    payload = {
        "task_id": task_id,
        "machine": "hub",
        "terminal": term_name,
        "repo": str(repo_root),
        "repo_name": repo_root.name,
        "worktree": str(wt),
        "branch": branch_name_for(task_id),
        "agent": effective_agent,
        "requested_agent": requested_agent,
        "isolation": isolation,
    }
    if failover_reason:
        payload["failover_reason"] = failover_reason
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"Started sandbox task '{term_name}'")
        print(f"  repo:     {repo_root}")
        print(f"  worktree: {wt}")
        print(f"  branch:   {payload['branch']}")
        print(f"  agent:    {effective_agent}")
        if failover_reason:
            print(f"  failover: {failover_reason}")
        print(f"  attach:   hc attach {term_name}")
    return 0


def _find_unmanaged_host_agents() -> list[tuple[int, str, str]]:
    """Find local interactive agy/claude/codex processes running outside Herdr (Linux /proc)."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    my_uid = os.getuid()
    found: list[tuple[int, str, str]] = []
    for entry in sorted(proc_root.iterdir(), key=lambda p: p.name):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            if entry.stat().st_uid != my_uid:
                continue
            raw_cmd = (entry / "cmdline").read_bytes()
            if not raw_cmd:
                continue
            argv = [part.decode(errors="replace") for part in raw_cmd.split(b"\x00") if part]
            if not argv:
                continue
            exe_name = Path(argv[0]).name
            if exe_name != "agy":
                continue
            # Ignore one-shot print/subcommand helper invocations.
            if any(
                flag in argv[1:]
                for flag in ("-p", "--print", "--prompt", "acp", "usage", "models", "mcp")
            ):
                continue
            raw_env = (entry / "environ").read_bytes()
            if b"HC_TERMINAL_ID=" in raw_env:
                continue
            cwd_name = Path(os.readlink(entry / "cwd")).name
            found.append((pid, exe_name, cwd_name))
        except OSError:
            continue
    return found


def _format_herdr_terminals(hc_bin: str) -> list[str]:
    res = subprocess.run([hc_bin, "ls", "--json"], capture_output=True, text=True, check=False)
    if res.returncode == 0 and res.stdout.strip():
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            terminals = data.get("terminals") or []
            if not terminals:
                return ["  (no live Herdr terminals)"]
            lines: list[str] = []
            for term in terminals:
                if not isinstance(term, dict):
                    continue
                addr = str(term.get("address") or "?")
                name = str(term.get("name") or "")
                labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
                agent = str(labels.get("agent") or term.get("agent") or "?")
                cwd = str(term.get("cwd") or "")
                where = str(labels.get("repo") or (Path(cwd).name if cwd else "?"))
                raw_status = term.get("status")
                if isinstance(raw_status, dict):
                    status_s = str(raw_status.get("state") or term.get("state") or "live")
                elif isinstance(raw_status, str) and raw_status:
                    status_s = raw_status
                else:
                    status_s = str(term.get("state") or "live")
                turn = term.get("turn")
                turn_s = f" (turn {turn})" if isinstance(turn, int) and turn > 0 else ""
                name_s = f" {name}" if name else ""
                lines.append(f"  ● {addr}{name_s}  [{agent}]  {where}  status={status_s}{turn_s}")
            return lines or ["  (no live Herdr terminals)"]

    fallback = subprocess.run([hc_bin, "ls", "--table"], capture_output=True, text=True, check=False)
    text = (fallback.stdout or fallback.stderr or "").strip()
    return [f"  {ln}" for ln in text.splitlines()] if text else ["  (no live Herdr terminals)"]


def cmd_ls(args: argparse.Namespace) -> int:
    machine = normalize_machine(getattr(args, "on", None))
    if machine is not None:
        script = f"""
ROOT={shlex.quote(args.worktree_root)}
echo "=== AI Worktrees ({machine}) ==="
if [ -d "$ROOT" ]; then
  FOUND=0
  for entry in "$ROOT"/*; do
    if [ -d "$entry" ]; then
      FOUND=1
      BR=$(git -C "$entry" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "?")
      printf '  %s  [%s]\n' "$entry" "$BR"
    fi
  done
  [ "$FOUND" -eq 0 ] && echo "  (none)"
else
  echo "  (none)"
fi
"""
        proc = _hc_exec_remote(machine, script, check=False)
        print((proc.stdout or proc.stderr).strip())
        return 0

    root = Path(args.worktree_root).expanduser()
    print("=== AI Worktrees (hub) ===")
    if root.is_dir():
        entries = sorted(p for p in root.iterdir() if p.is_dir())
        if entries:
            for entry in entries:
                branch = subprocess.run(
                    ["git", "-C", str(entry), "rev-parse", "--abbrev-ref", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.strip() or "?"
                print(f"  {entry}  [{branch}]")
        else:
            print("  (none)")
    else:
        print("  (none)")

    hc_bin = shutil.which("hc")
    if hc_bin:
        print("\n=== Herdr Terminals (All Machines) ===")
        for line in _format_herdr_terminals(hc_bin):
            print(line)

    unmanaged = _find_unmanaged_host_agents()
    if unmanaged:
        print("\n=== Unmanaged Host Agents (Outside Herdr) ===")
        for pid, exe_name, cwd_name in unmanaged:
            print(f"  PID {pid}  [{exe_name}]  {cwd_name}  (outside Herdr)")
        print("  Hint: run 'exec zsh' and relaunch agy/agyf to track live progress in Herdr App and /tasks.")
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    task_id = validate_task_id(args.task_id)
    machine = normalize_machine(getattr(args, "on", None))
    branch = branch_name_for(task_id)
    if machine is not None:
        script = f"""
REPO_ARG={shlex.quote(args.repo)}
TASK_ID={shlex.quote(task_id)}
BRANCH={shlex.quote(branch)}
WT_ROOT={shlex.quote(args.worktree_root)}
{REMOTE_RESOLVE_REPO_SH}
REPO_ROOT=$(cd "$CANDIDATE" && pwd -P)
REPO_NAME=$(basename "$REPO_ROOT")
WT_ROOT_REAL=$(cd "$WT_ROOT" 2>/dev/null && pwd -P || echo "$WT_ROOT")
WT="$WT_ROOT_REAL/$REPO_NAME-$TASK_ID"
if [ -d "$WT" ]; then
  echo "=== Worktree status ({machine}): $WT ==="
  git -C "$WT" status -sb || true
fi
echo ""
echo "=== Commits on $BRANCH vs HEAD ==="
git -C "$REPO_ROOT" log --oneline "HEAD..$BRANCH" || true
echo ""
echo "=== Diff stat HEAD...$BRANCH ==="
git -C "$REPO_ROOT" diff --stat "HEAD...$BRANCH" || true
"""
        proc = _hc_exec_remote(machine, script, check=False)
        print((proc.stdout or proc.stderr).strip())
        return proc.returncode

    repo_root = resolve_main_repo(Path(args.repo))
    wt = worktree_dir_for(repo_root, task_id, Path(args.worktree_root))
    if wt.is_dir():
        print(f"=== Worktree status: {wt} ===")
        subprocess.run(["git", "-C", str(wt), "status", "-sb"], check=False)
    print(f"\n=== Commits on {branch} vs HEAD ===")
    subprocess.run(["git", "-C", str(repo_root), "log", "--oneline", f"HEAD..{branch}"], check=False)
    print(f"\n=== Diff stat HEAD...{branch} ===")
    subprocess.run(["git", "-C", str(repo_root), "diff", "--stat", f"HEAD...{branch}"], check=False)
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    task_id = validate_task_id(args.task_id)
    machine = normalize_machine(getattr(args, "on", None))
    term_name = terminal_name_for(task_id)
    branch = branch_name_for(task_id)

    if machine is not None:
        full_term = f"{machine}/{term_name}"
        hc_bin = shutil.which("hc")
        if hc_bin:
            subprocess.run([hc_bin, "kill", full_term], capture_output=True, check=False)
            subprocess.run([hc_bin, "rm", full_term], capture_output=True, check=False)
        force_flag = "--force" if args.force else ""
        del_branch = "1" if args.delete_branch else "0"
        b_flag = "-D" if args.force else "-d"
        script = f"""
REPO_ARG={shlex.quote(args.repo)}
TASK_ID={shlex.quote(task_id)}
BRANCH={shlex.quote(branch)}
WT_ROOT={shlex.quote(args.worktree_root)}
HOME_ROOT={shlex.quote(args.sandbox_home_root)}
{REMOTE_RESOLVE_REPO_SH}
REPO_ROOT=$(cd "$CANDIDATE" && pwd -P)
REPO_NAME=$(basename "$REPO_ROOT")
WT_ROOT_REAL=$(cd "$WT_ROOT" 2>/dev/null && pwd -P || echo "$WT_ROOT")
WT="$WT_ROOT_REAL/$REPO_NAME-$TASK_ID"
if [ -d "$WT" ]; then
  git -C "$REPO_ROOT" worktree remove {force_flag} "$WT"
fi
SB_HOME="$HOME_ROOT/$REPO_NAME-$TASK_ID"
[ -d "$SB_HOME" ] && rm -rf "$SB_HOME"
if [ "{del_branch}" = "1" ]; then
  git -C "$REPO_ROOT" branch {b_flag} "$BRANCH" || true
fi
echo "Cleaned remote AI task '$TASK_ID' on {machine} ($WT)"
"""
        proc = _hc_exec_remote(machine, script)
        print(proc.stdout.strip())
        return 0

    repo_root = resolve_main_repo(Path(args.repo))
    wt = worktree_dir_for(repo_root, task_id, Path(args.worktree_root))

    hc_bin = shutil.which("hc")
    if hc_bin:
        subprocess.run([hc_bin, "kill", term_name], capture_output=True, check=False)
        subprocess.run([hc_bin, "rm", term_name], capture_output=True, check=False)

    if wt.exists():
        rm_cmd = ["git", "-C", str(repo_root), "worktree", "remove"]
        if args.force:
            rm_cmd.append("--force")
        rm_cmd.append(str(wt))
        subprocess.run(rm_cmd, check=True)

    sandbox_home = Path(args.sandbox_home_root).expanduser() / wt.name
    if sandbox_home.exists():
        shutil.rmtree(sandbox_home)

    if args.delete_branch:
        flag = "-D" if args.force else "-d"
        subprocess.run(["git", "-C", str(repo_root), "branch", flag, branch], check=False)

    print(f"Cleaned AI task '{task_id}' ({wt})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ai-task",
        description="Orchestrate Git Worktree + Sandbox + Herdr AI coding tasks across machines.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Create worktree and launch sandboxed agent in Herdr.")
    p_start.add_argument("repo", help="Path or workspace name of the target Git repository.")
    p_start.add_argument("task_id", help="Short task identifier (branch becomes ai/<task_id>).")
    p_start.add_argument("--on", default=None, help="Target Herdr machine (e.g. laptop, imac).")
    p_start.add_argument(
        "--agent",
        type=normalize_agent_name,
        choices=("claude", "claude-fable", "agy", "gemini", "codex"),
        default="claude",
    )
    p_start.add_argument("--prompt", default=None, help="Initial task prompt.")
    p_start.add_argument("--base", default=None, help="Optional base git ref.")
    p_start.add_argument("--worktree-root", default=str(DEFAULT_WORKTREE_ROOT))
    p_start.add_argument("--foreground", action="store_true", help="Run directly without Herdr.")
    p_start.add_argument("--json", action="store_true", help="Print task metadata as JSON.")
    p_start.set_defaults(func=cmd_start)

    p_ls = sub.add_parser("ls", help="List AI worktrees and Herdr terminals.")
    p_ls.add_argument("--on", default=None, help="Inspect worktrees on a specific Herdr machine.")
    p_ls.add_argument("--worktree-root", default=str(DEFAULT_WORKTREE_ROOT))
    p_ls.set_defaults(func=cmd_ls)

    p_diff = sub.add_parser("diff", help="Inspect worktree status, commits, and diff stat.")
    p_diff.add_argument("repo")
    p_diff.add_argument("task_id")
    p_diff.add_argument("--on", default=None, help="Target Herdr machine.")
    p_diff.add_argument("--worktree-root", default=str(DEFAULT_WORKTREE_ROOT))
    p_diff.set_defaults(func=cmd_diff)

    p_clean = sub.add_parser("clean", help="Stop Herdr terminal, remove worktree and sandbox home.")
    p_clean.add_argument("repo")
    p_clean.add_argument("task_id")
    p_clean.add_argument("--on", default=None, help="Target Herdr machine.")
    p_clean.add_argument("--delete-branch", action="store_true")
    p_clean.add_argument("--force", action="store_true")
    p_clean.add_argument("--worktree-root", default=str(DEFAULT_WORKTREE_ROOT))
    p_clean.add_argument("--sandbox-home-root", default=str(DEFAULT_SANDBOX_HOME_ROOT))
    p_clean.set_defaults(func=cmd_clean)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, subprocess.CalledProcessError) as exc:
        print(f"ai-task: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
