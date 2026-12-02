#!/usr/bin/env python3
"""Build multi-task Conventional Commit SFT dataset (aic + aim) on Colab.

Extracts real atomic Conventional Commits from permissive open-source repositories,
constructs single-commit (`all`) and multi-commit atomic grouping (`grouped`)
examples using the exact prompt format of `nix/modules/core/git-commit.py`, and
writes train/val JSONL splits plus an imatrix calibration text file.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import random
import re
import subprocess
from typing import Any

SEED = 42
REPOS_DIR = Path("/tmp/cc_repos")
OUT_DIR = Path("/content/data")

TARGET_TRAIN_ALL = 850
TARGET_TRAIN_GROUPED = 1050
TARGET_VAL_ALL = 80
TARGET_VAL_GROUPED = 80

# Permissive-licensed repos with strong Conventional Commit histories across
# Python, Rust, TypeScript, Go, Nix, Ansible/YAML, Shell, and Lua.
REPOS: list[tuple[str, str]] = [
    ("jdx_mise", "https://github.com/jdx/mise.git"),
    ("orhun_git_cliff", "https://github.com/orhun/git-cliff.git"),
    ("lazyvim", "https://github.com/LazyVim/LazyVim.git"),
    ("vitejs_vite", "https://github.com/vitejs/vite.git"),
    ("nuxt_cli", "https://github.com/nuxt/cli.git"),
    ("unjs_nitro", "https://github.com/unjs/nitro.git"),
    ("ansible_lint", "https://github.com/ansible/ansible-lint.git"),
    ("charm_huh", "https://github.com/charmbracelet/huh.git"),
    ("commitlint", "https://github.com/conventional-changelog/commitlint.git"),
    ("release_please", "https://github.com/googleapis/release-please.git"),
    ("getsops_sops", "https://github.com/getsops/sops.git"),
    ("home_manager", "https://github.com/nix-community/home-manager.git"),
]

COMMIT_TYPES = [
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

TYPE_ORDER = {
    "build": 0,
    "refactor": 1,
    "feat": 2,
    "fix": 3,
    "perf": 4,
    "style": 5,
    "test": 6,
    "docs": 7,
    "ci": 8,
    "chore": 9,
}

MAX_TOTAL_PROMPT_CHARS = 12000  # Keeps SFT sequences well within 4096 tokens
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

# Must stay byte-for-byte identical to nix/modules/core/git-commit.py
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

CC_HEADER_RE = re.compile(
    r"^(feat|fix|refactor|perf|docs|test|ci|build|chore|style)"
    r"(?:\(([a-zA-Z0-9_./-]+)\))?:\s+(.+)$"
)
PR_SUFFIX_RE = re.compile(r"\s*\(#\d+\)\s*$")
BOT_SKIP_RE = re.compile(
    r"^(chore|build)\((deps|deps-dev|release|main)\)|"
    r"^chore:\s*(release|bump|update snapshot|auto)|"
    r"^revert\b|^merge\b|dependabot|renovate",
    re.IGNORECASE,
)
TRAILER_RE = re.compile(
    r"^\s*(co-authored-by|signed-off-by|reviewed-by|acked-by|fixes|closes|resolves|pr|pull request)\s*[:#]",
    re.IGNORECASE,
)


def is_lockfile_or_generated(path: str) -> bool:
    return any(p.search(path) for p in LOCKFILE_PATTERNS)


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
    max_total_chars: int = MAX_TOTAL_PROMPT_CHARS,
) -> str:
    sorted_entries = sorted(file_entries, key=lambda item: item["path"])
    manifest_lines = [f"Changed files ({len(sorted_entries)}):"]
    for entry in sorted_entries:
        status = entry.get("status", "M")
        path = entry["path"]
        untracked = entry.get("untracked", False)
        is_binary = entry.get("binary", False)
        added = entry.get("added", 0)
        deleted = entry.get("deleted", 0)
        tag = "[A] (untracked)" if (untracked and status == "A") else f"[{status}]"
        if is_binary:
            manifest_lines.append(f"- {tag} {path} (binary)")
        else:
            manifest_lines.append(f"- {tag} {path} (+{added} -{deleted})")

    manifest = "\n".join(manifest_lines)
    remaining_budget = max(1600, max_total_chars - len(manifest) - 128)
    patch_blocks: list[str] = []
    per_file_floor = 160
    count = max(1, len(sorted_entries))
    for idx, entry in enumerate(sorted_entries):
        path = entry["path"]
        status = entry.get("status", "M")
        is_binary = entry.get("binary", False)
        header = f"### File: {path} [{status}]"
        if is_binary:
            block = f"{header}\n[binary file changed]"
        else:
            diff_body = truncate_diff(path, entry.get("diff", ""))
            files_left = count - idx
            max_for_this = max(
                per_file_floor,
                remaining_budget - (files_left - 1) * per_file_floor,
            )
            block = f"{header}\n{diff_body}" if diff_body else header
            if len(block) > max_for_this:
                cut = max(len(header) + 1, max_for_this - 32)
                block = block[:cut].rstrip("\n") + "\n[... diff truncated ...]"
        patch_blocks.append(block)
        remaining_budget = max(0, remaining_budget - len(block) - 2)
    return manifest + "\n\n" + "\n\n".join(patch_blocks)


def clean_body(raw_body: str) -> str:
    if not raw_body:
        return ""
    lines = []
    for line in raw_body.splitlines():
        s = line.strip()
        if not s:
            continue
        if TRAILER_RE.match(s) or s.startswith("http://") or s.startswith("https://"):
            continue
        if s.startswith("*") or s.startswith("- "):
            lines.append("- " + s.lstrip("*- ").strip())
        elif len(lines) < 3 and len(s) <= 120:
            lines.append(f"- {s}")
        if len(lines) >= 4:
            break
    # Keep concise bodies only when actually structured; otherwise keep empty
    if len(lines) < 2:
        return ""
    joined = "\n".join(lines)
    return joined if len(joined) <= 320 else ""


def clone_repo(name: str, url: str) -> Path | None:
    dest = REPOS_DIR / name
    if dest.exists():
        return dest
    proc = subprocess.run(
        ["git", "clone", "--depth", "450", "--single-branch", "-q", url, str(dest)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(f"[warn] failed to clone {url}: {proc.stderr.strip()}")
        return None
    return dest


def split_commit_patches(raw_diff: str) -> dict[str, str]:
    patches: dict[str, str] = {}
    chunks = re.split(r"(?m)^(?=diff --git )", raw_diff)
    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk.startswith("diff --git "):
            continue
        first_line = chunk.splitlines()[0]
        m = re.match(r"^diff --git a/(.+?) b/(.+)$", first_line)
        if not m:
            continue
        b_path = m.group(2).strip('"')
        patches[b_path] = chunk
    return patches


def extract_commits_from_repo(repo_name: str, repo_dir: Path) -> list[dict[str, Any]]:
    log_proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "log",
            "--no-merges",
            "-n",
            "420",
            "--format=%H%x1f%s%x1f%b%x1e",
        ],
        capture_output=True,
        text=True,
        errors="replace",
    )
    if log_proc.returncode != 0:
        return []

    extracted: list[dict[str, Any]] = []
    rng = random.Random(f"{SEED}-{repo_name}")
    for record in log_proc.stdout.split("\x1e"):
        record = record.strip()
        if not record:
            continue
        parts = record.split("\x1f")
        if len(parts) < 2:
            continue
        sha = parts[0].strip()
        raw_subject = parts[1].strip()
        raw_body = parts[2].strip() if len(parts) > 2 else ""

        if BOT_SKIP_RE.search(raw_subject):
            continue
        m = CC_HEADER_RE.match(raw_subject)
        if not m:
            continue
        commit_type = m.group(1).lower()
        scope = re.sub(r"[^a-z0-9_./-]", "", (m.group(2) or "").lower()).strip("/.-")
        subject = PR_SUFFIX_RE.sub("", m.group(3)).strip().rstrip(".! ")
        subject = re.sub(r"\s+", " ", subject)
        if not (8 <= len(subject) <= 68):
            continue
        if re.fullmatch(r"[A-Z][a-z]+", subject.split(" ", 1)[0]):
            subject = subject[0].lower() + subject[1:]

        stat_proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_dir),
                "diff-tree",
                "--no-commit-id",
                "--name-status",
                "-r",
                "-M",
                sha,
            ],
            capture_output=True,
            text=True,
            errors="replace",
        )
        if stat_proc.returncode != 0:
            continue

        file_statuses: list[tuple[str, str]] = []
        for line in stat_proc.stdout.splitlines():
            cols = line.split("\t")
            if len(cols) < 2:
                continue
            code = cols[0][0]
            path = cols[-1].strip()
            if code in ("A", "M", "D", "R"):
                file_statuses.append((code, path))

        if not (1 <= len(file_statuses) <= 8):
            continue
        if all(is_lockfile_or_generated(p) for _, p in file_statuses):
            continue

        diff_proc = subprocess.run(
            ["git", "-C", str(repo_dir), "show", "--format=", "--unified=3", sha],
            capture_output=True,
            text=True,
            errors="replace",
        )
        if diff_proc.returncode != 0 or not diff_proc.stdout.strip():
            continue
        patches = split_commit_patches(diff_proc.stdout)

        entries: list[dict[str, Any]] = []
        for status_code, path in file_statuses:
            diff_text = patches.get(path, "")
            is_binary = "Binary files " in diff_text and " differ" in diff_text
            added, deleted = (0, 0) if is_binary else count_diff_stats(diff_text)
            if not diff_text and not is_binary:
                continue
            untracked = status_code == "A" and rng.random() < 0.35
            entries.append(
                {
                    "path": path,
                    "status": status_code,
                    "untracked": untracked,
                    "binary": is_binary,
                    "added": added,
                    "deleted": deleted,
                    "diff": diff_text,
                }
            )

        if not entries:
            continue

        extracted.append(
            {
                "repo": repo_name,
                "sha": sha,
                "type": commit_type,
                "scope": scope,
                "subject": subject,
                "body": clean_body(raw_body),
                "entries": entries,
            }
        )

    return extracted


def make_all_example(commit: dict[str, Any]) -> dict[str, Any]:
    prompt = format_changes_prompt(commit["entries"])
    target = {
        "type": commit["type"],
        "scope": commit["scope"],
        "subject": commit["subject"],
        "body": commit["body"],
    }
    return {
        "mode": "all",
        "repo": commit["repo"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT_ALL},
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": json.dumps(target, ensure_ascii=False)},
        ],
        "meta": {
            "files": sorted(e["path"] for e in commit["entries"]),
            "target": target,
        },
    }


def make_grouped_example(
    pool: list[dict[str, Any]],
    by_repo: dict[str, list[dict[str, Any]]],
    rng: random.Random,
) -> dict[str, Any] | None:
    k = rng.choices([1, 2, 3, 4], weights=[0.15, 0.40, 0.30, 0.15], k=1)[0]
    same_repo = rng.random() < 0.65

    chosen: list[dict[str, Any]] = []
    used_paths: set[str] = set()
    used_shas: set[str] = set()

    if same_repo:
        eligible_repos = [r for r, cs in by_repo.items() if len(cs) >= k]
        candidates = by_repo[rng.choice(eligible_repos)] if eligible_repos else pool
    else:
        candidates = pool

    attempts = 0
    while len(chosen) < k and attempts < 40:
        attempts += 1
        c = rng.choice(candidates)
        if c["sha"] in used_shas:
            continue
        c_paths = {e["path"] for e in c["entries"]}
        if used_paths & c_paths:
            continue
        if len(used_paths) + len(c_paths) > 12:
            continue
        chosen.append(c)
        used_paths |= c_paths
        used_shas.add(c["sha"])

    if not chosen:
        return None

    combined_entries = [e for c in chosen for e in c["entries"]]
    prompt = format_changes_prompt(combined_entries)

    # Order target commits logically by commit type then first path.
    ordered_commits = sorted(
        chosen,
        key=lambda c: (TYPE_ORDER.get(c["type"], 9), sorted(e["path"] for e in c["entries"])[0]),
    )
    target = {
        "commits": [
            {
                "files": sorted(e["path"] for e in c["entries"]),
                "type": c["type"],
                "scope": c["scope"],
                "subject": c["subject"],
                "body": c["body"],
            }
            for c in ordered_commits
        ]
    }
    return {
        "mode": "grouped",
        "repo": chosen[0]["repo"] if same_repo else "mixed",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT_GROUPED},
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": json.dumps(target, ensure_ascii=False)},
        ],
        "meta": {
            "files": sorted(used_paths),
            "k": len(ordered_commits),
            "target": target,
        },
    }


def main() -> None:
    REPOS_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"Cloning {len(REPOS)} open-source repositories...")
    cloned: list[tuple[str, Path]] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(clone_repo, name, url): name for name, url in REPOS}
        for fut in as_completed(futs):
            name = futs[fut]
            res = fut.result()
            if res is not None:
                cloned.append((name, res))

    print(f"Extracting Conventional Commits from {len(cloned)} repos...")
    all_commits: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(extract_commits_from_repo, n, p): n for n, p in cloned}
        for fut in as_completed(futs):
            name = futs[fut]
            commits = fut.result()
            print(f"  {name}: {len(commits)} clean Conventional Commits")
            all_commits.extend(commits)

    rng = random.Random(SEED)
    # Stratified 90/10 split by commit type so zero commits overlap between train and val.
    by_type: dict[str, list[dict[str, Any]]] = {}
    for c in all_commits:
        by_type.setdefault(c["type"], []).append(c)

    train_pool: list[dict[str, Any]] = []
    val_pool: list[dict[str, Any]] = []
    for ctype, items in sorted(by_type.items()):
        rng.shuffle(items)
        val_n = max(2, int(round(len(items) * 0.12))) if len(items) >= 10 else max(1, len(items) // 5)
        val_pool.extend(items[:val_n])
        train_pool.extend(items[val_n:])

    train_shas = {c["sha"] for c in train_pool}
    val_shas = {c["sha"] for c in val_pool}
    assert not (train_shas & val_shas), "Train/val commit overlap detected!"
    print(f"Split atomic commits: train_pool={len(train_pool)}, val_pool={len(val_pool)}")

    def build_split(
        pool: list[dict[str, Any]],
        n_all: int,
        n_grouped: int,
        split_seed: int,
    ) -> list[dict[str, Any]]:
        srng = random.Random(split_seed)
        by_repo: dict[str, list[dict[str, Any]]] = {}
        for c in pool:
            by_repo.setdefault(c["repo"], []).append(c)

        # Prioritize multi-file commits slightly while covering all types cleanly.
        shuffled = list(pool)
        srng.shuffle(shuffled)
        examples: list[dict[str, Any]] = []

        idx = 0
        while len(examples) < n_all and shuffled:
            examples.append(make_all_example(shuffled[idx % len(shuffled)]))
            idx += 1

        grouped_count = 0
        attempts = 0
        while grouped_count < n_grouped and attempts < n_grouped * 5:
            attempts += 1
            ex = make_grouped_example(pool, by_repo, srng)
            if ex is not None:
                examples.append(ex)
                grouped_count += 1

        srng.shuffle(examples)
        return examples

    train_examples = build_split(train_pool, TARGET_TRAIN_ALL, TARGET_TRAIN_GROUPED, SEED + 1)
    val_examples = build_split(val_pool, TARGET_VAL_ALL, TARGET_VAL_GROUPED, SEED + 2)

    train_path = OUT_DIR / "train.jsonl"
    val_path = OUT_DIR / "val.jsonl"
    with train_path.open("w", encoding="utf-8") as f:
        for ex in train_examples:
            f.write(json.dumps(ex, ensure_ascii=False) + "\n")
    with val_path.open("w", encoding="utf-8") as f:
        for ex in val_examples:
            f.write(json.dumps(ex, ensure_ascii=False) + "\n")

    # Build imatrix calibration text directly matching ChatML prompt + JSON target format.
    calib_samples = rng.sample(train_examples, min(32, len(train_examples)))
    calib_blocks = []
    for ex in calib_samples:
        msgs = ex["messages"]
        block = (
            f"<|im_start|>system\n{msgs[0]['content']}<|im_end|>\n"
            f"<|im_start|>user\n{msgs[1]['content']}<|im_end|>\n"
            f"<|im_start|>assistant\n{msgs[2]['content']}<|im_end|>\n"
        )
        calib_blocks.append(block)
    calib_path = OUT_DIR / "imatrix_calib.txt"
    calib_path.write_text("\n".join(calib_blocks), encoding="utf-8")

    stats = {
        "repos_cloned": len(cloned),
        "total_extracted_commits": len(all_commits),
        "train_pool_commits": len(train_pool),
        "val_pool_commits": len(val_pool),
        "train_examples": len(train_examples),
        "train_all": sum(1 for x in train_examples if x["mode"] == "all"),
        "train_grouped": sum(1 for x in train_examples if x["mode"] == "grouped"),
        "val_examples": len(val_examples),
        "val_all": sum(1 for x in val_examples if x["mode"] == "all"),
        "val_grouped": sum(1 for x in val_examples if x["mode"] == "grouped"),
        "type_distribution": {k: len(v) for k, v in sorted(by_type.items())},
    }
    (OUT_DIR / "dataset_stats.json").write_text(
        json.dumps(stats, indent=2), encoding="utf-8"
    )
    print("Dataset build complete:")
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
