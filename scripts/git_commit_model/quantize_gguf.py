#!/usr/bin/env python3
"""Convert merged HF model to GGUF, compute imatrix, quantize to Q4_K_M, and smoke-test."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import urllib.request
import zipfile

MERGED_DIR = Path("/content/merged_hf")
LLAMA_REPO = Path("/content/llama.cpp")
LLAMA_BIN_DIR = Path("/content/llama-bin")
CALIB_FILE = Path("/content/data/imatrix_calib.txt")
BF16_GGUF = Path("/content/dotfiles-git-commit-bf16.gguf")
IMATRIX_FILE = Path("/content/imatrix.dat")
Q4_GGUF = Path("/content/dotfiles-git-commit-q4_k_m.gguf")


def run(cmd: list[str], *, env: dict[str, str] | None = None, timeout: int | None = None) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, env=env, timeout=timeout)


def ensure_llama_cpp_repo() -> None:
    if not LLAMA_REPO.exists():
        run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "https://github.com/ggml-org/llama.cpp.git",
                str(LLAMA_REPO),
            ]
        )


def find_binary(root: Path, name: str) -> Path | None:
    for p in root.rglob(name):
        if p.is_file() and os.access(p, os.X_OK):
            return p
    return None


def download_prebuilt_binaries() -> tuple[Path, Path | None, Path | None] | None:
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest",
            headers={"User-Agent": "dotfiles-git-commit-builder"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            release = json.loads(resp.read().decode("utf-8"))
        assets = release.get("assets", [])
        chosen = None
        for asset in assets:
            name = asset.get("name", "")
            if "bin-ubuntu-x64" in name and (name.endswith(".tar.gz") or name.endswith(".zip")):
                chosen = asset
                break
        if not chosen:
            return None

        LLAMA_BIN_DIR.mkdir(parents=True, exist_ok=True)
        archive_path = LLAMA_BIN_DIR / chosen["name"]
        print(f"Downloading prebuilt llama.cpp binaries: {chosen['browser_download_url']}")
        urllib.request.urlretrieve(chosen["browser_download_url"], archive_path)
        if archive_path.name.endswith(".tar.gz"):
            with tarfile.open(archive_path, "r:gz") as tf:
                tf.extractall(LLAMA_BIN_DIR)
        else:
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(LLAMA_BIN_DIR)

        q_bin = find_binary(LLAMA_BIN_DIR, "llama-quantize")
        i_bin = find_binary(LLAMA_BIN_DIR, "llama-imatrix")
        c_bin = find_binary(LLAMA_BIN_DIR, "llama-cli")
        if q_bin is None:
            return None

        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = f"{q_bin.parent}:{env.get('LD_LIBRARY_PATH', '')}"
        test_proc = subprocess.run([str(q_bin), "--help"], env=env, capture_output=True)
        if test_proc.returncode not in (0, 1):
            return None
        return q_bin, i_bin, c_bin
    except Exception as exc:
        print(f"[warn] prebuilt llama.cpp download failed ({exc}); falling back to source build.")
        return None


def build_llama_binaries() -> tuple[Path, Path | None, Path | None]:
    build_dir = LLAMA_REPO / "build"
    q_bin = find_binary(build_dir, "llama-quantize") if build_dir.exists() else None
    if q_bin is None:
        run(
            [
                "cmake",
                "-S",
                str(LLAMA_REPO),
                "-B",
                str(build_dir),
                "-DGGML_CUDA=OFF",
                "-DLLAMA_CURL=OFF",
                "-DLLAMA_BUILD_TESTS=OFF",
                "-DLLAMA_BUILD_EXAMPLES=OFF",
                "-DLLAMA_BUILD_SERVER=OFF",
            ]
        )
        run(
            [
                "cmake",
                "--build",
                str(build_dir),
                "--config",
                "Release",
                "--target",
                "llama-quantize",
                "llama-imatrix",
                "-j",
                str(os.cpu_count() or 4),
            ]
        )
        q_bin = find_binary(build_dir, "llama-quantize")
    assert q_bin is not None, "Failed to build llama-quantize"
    return (
        q_bin,
        find_binary(build_dir, "llama-imatrix"),
        find_binary(build_dir, "llama-cli") or find_binary(build_dir, "llama-completion"),
    )


def main() -> None:
    assert MERGED_DIR.exists(), f"Merged HF directory not found: {MERGED_DIR}"
    ensure_llama_cpp_repo()

    # 1. Convert HF safetensors -> BF16 GGUF (reuse if already converted)
    if not BF16_GGUF.exists() or BF16_GGUF.stat().st_size == 0:
        run(
            [
                "python3",
                str(LLAMA_REPO / "convert_hf_to_gguf.py"),
                str(MERGED_DIR),
                "--outfile",
                str(BF16_GGUF),
                "--outtype",
                "bf16",
            ]
        )
    print(f"BF16 GGUF size: {BF16_GGUF.stat().st_size / (1024**3):.2f} GiB")

    # 2. Obtain llama-quantize / llama-imatrix / llama-cli
    bins = download_prebuilt_binaries() or build_llama_binaries()
    quantize_bin, imatrix_bin, cli_bin = bins
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = f"{quantize_bin.parent}:{env.get('LD_LIBRARY_PATH', '')}"

    # 3. Compute importance matrix on git-diff + JSON calibration samples (time-bounded)
    use_imatrix = False
    if imatrix_bin is not None and CALIB_FILE.exists():
        try:
            run(
                [
                    str(imatrix_bin),
                    "-m",
                    str(BF16_GGUF),
                    "-f",
                    str(CALIB_FILE),
                    "-o",
                    str(IMATRIX_FILE),
                    "--chunks",
                    "12",
                    "-c",
                    "512",
                    "-t",
                    str(os.cpu_count() or 4),
                ],
                env=env,
                timeout=180,
            )
            use_imatrix = IMATRIX_FILE.exists() and IMATRIX_FILE.stat().st_size > 0
            print(f"Importance matrix ready: {use_imatrix}")
        except Exception as exc:
            print(f"[warn] llama-imatrix skipped ({exc}); using standard Q4_K_M quantization.")

    # 4. Quantize BF16 -> Q4_K_M
    if Q4_GGUF.exists():
        Q4_GGUF.unlink()
    q_cmd = [str(quantize_bin)]
    if use_imatrix:
        q_cmd.extend(["--imatrix", str(IMATRIX_FILE)])
    q_cmd.extend([str(BF16_GGUF), str(Q4_GGUF), "Q4_K_M"])
    run(q_cmd, env=env)

    q4_gib = Q4_GGUF.stat().st_size / (1024**3)
    print(f"Quantized Q4_K_M GGUF ready: {Q4_GGUF} ({q4_gib:.2f} GiB)")

    # Remove large intermediate BF16 file to free VM disk
    BF16_GGUF.unlink(missing_ok=True)

    # 5. Quick smoke test on Colab before download
    if cli_bin is not None:
        smoke_prompt = (
            "<|im_start|>system\n"
            "You generate concise Conventional Commit messages from Git repository changes.\n"
            'Respond ONLY with a valid JSON object matching the requested schema:\n'
            '- "type": one of "feat", "fix", "refactor", "perf", "docs", "test", "ci", "build", "chore", "style"\n'
            '- "scope": optional short lowercase component/module name (empty string "" if broad or root-level)\n'
            '- "subject": concise imperative lowercase summary (<= 68 chars, no trailing period, no PR numbers)\n'
            '- "body": optional newline-separated "- " bullet points only when multiple distinct changes need explanation; otherwise ""'
            "<|im_end|>\n"
            "<|im_start|>user\n"
            "Changed files (1):\n"
            "- [M] nix/modules/core/zsh-aliases.nix (+3 -1)\n\n"
            "### File: nix/modules/core/zsh-aliases.nix [M]\n"
            "diff --git a/nix/modules/core/zsh-aliases.nix b/nix/modules/core/zsh-aliases.nix\n"
            "--- a/nix/modules/core/zsh-aliases.nix\n"
            "+++ b/nix/modules/core/zsh-aliases.nix\n"
            "@@ -60,2 +60,4 @@\n"
            "-    aic() { _agy_commit all \"$@\"; }\n"
            "+    aic() { _git_commit all \"$@\"; }\n"
            "+    aim() { _git_commit grouped \"$@\"; }\n"
            "<|im_end|>\n"
            "<|im_start|>assistant\n"
        )
        proc = subprocess.run(
            [
                str(cli_bin),
                "-m",
                str(Q4_GGUF),
                "-p",
                smoke_prompt,
                "-n",
                "128",
                "--temp",
                "0.1",
                "--no-conversation",
                "--single-turn",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        print("Smoke-test output snippet:")
        print(proc.stdout[-500:] if proc.stdout else proc.stderr[-500:])


if __name__ == "__main__":
    main()
