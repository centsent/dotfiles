# Local Fine-Tuned Git Commit Model (`dotfiles-git-commit`)

This directory contains the reproducible Google Colab fine-tuning, evaluation, and GGUF quantization pipeline used to replace `agy` inside the local `aic` and `aim` Zsh helpers.

## 1. Model Research & Selection

### Target Workstation Constraints
- **GPU**: NVIDIA GeForce RTX 3070 (8 GiB VRAM; ~2.4 GiB occupied during normal Hyprland + Firefox + terminal desktop usage, leaving **~5.6 GiB free VRAM**).
- **Local Runtime**: Ollama `0.35.1` (CUDA enabled on Gentoo; Homebrew `ollama` on macOS).
- **Workload**: Two structured JSON generation tasks over `git status` + unified diffs (`num_ctx = 6144`):
  1. `aic` (`--mode all`): Single concise Conventional Commit JSON (`type`, `scope`, `subject`, `body`).
  2. `aim` (`--mode grouped`): Partition uncommitted working-tree files into ordered atomic Conventional Commits (`commits[]` with exact `files`, `type`, `scope`, `subject`, `body`).

### Candidate Comparison

| Candidate Model | Params / Arch | Q4_K_M + 16K KV VRAM | Pros | Cons / Tradeoffs | Decision |
|---|---|---:|---|---|---|
| **`Qwen/Qwen3-4B-Instruct-2507`** | 4.0B dense text-only (`qwen3`, Apache-2.0) | **~3.1 GiB** | Dedicated **non-thinking** Instruct release (no `<think>` token conflict with Ollama JSON schemas), 256K native context, clean `transformers` + `peft` + `llama.cpp` + Ollama support, fits 100% in RTX 3070 VRAM with >2 GiB headroom | Slightly smaller raw capacity than 7B/8B before fine-tuning (resolved by task-specific LoRA SFT) | **Selected** |
| `Qwen/Qwen3.5-4B` | 4.0B multimodal + Gated DeltaNet | ~3.6 GiB | Strong agentic reasoning | Multimodal vision projector + hybrid Gated DeltaNet + default `<think>` blocks complicate LoRA->GGUF export and add latency under strict JSON grammar decoding | Rejected |
| `google/gemma-4-E4B-it` | Effective 4B multimodal (PLE) | ~4.0+ GiB | Apache-2.0, strong tool calling | Vision/audio towers and PLE tables inflate footprint; trails Qwen dense models on raw code diff formatting | Rejected |
| `Qwen/Qwen2.5-Coder-7B-Instruct` | 7.6B dense (`qwen2`) | ~5.6–6.2 GiB | Strong out-of-the-box code understanding, no `<think>` tokens | Sits at/above the ~5.6 GiB free VRAM ceiling on RTX 3070 alongside desktop apps, risking partial CPU offload and 3–4x slower inference | Rejected |

## 2. Multi-Task SFT Dataset (`build_dataset.py`)

To avoid leaking any private workspace code to Colab while matching the exact input format of [git-commit.py](../../nix/modules/core/git-commit.py), [build_dataset.py](build_dataset.py) clones 12 permissive open-source Conventional Commit repositories (`jdx/mise`, `orhun/git-cliff`, `LazyVim/LazyVim`, `vitejs/vite`, `nuxt/cli`, `unjs/nitro`, `ansible/ansible-lint`, `charmbracelet/huh`, `conventional-changelog/commitlint`, `googleapis/release-please`, `getsops/sops`, `nix-community/home-manager`):

- Extracted **2,383** clean, non-merge, non-bot Conventional Commits (stripping GitHub PR suffixes `(#1234)` and trailers), split with **zero commit overlap** into `2,098` train-pool and `285` val-pool commits.
- Synthesized **1,900 training examples** (`850` `all` + `1,050` `grouped`) and **160 validation examples** (`80` `all` + `80` `grouped`).
- For `grouped` (`aim`) examples, $K \in \{1, 2, 3, 4\}$ real atomic commits with pairwise-disjoint file sets are combined into a single lexicographically sorted working-tree diff manifest, teaching true multi-file cohesion (keeping coupled code + tests together while splitting unrelated concerns).

## 3. Colab Fine-Tuning & Quantization Results

Trained on Google Colab (`NVIDIA A100-SXM4-40GB`, `torch 2.14.1+cu130`, `transformers 5.22.1`) via [train_and_eval.py](train_and_eval.py):
- **Method**: Native `bfloat16` LoRA (`r=32`, `lora_alpha=64`, `lora_dropout=0.05` on `q/k/v/o/gate/up/down_proj`; `66.1M` trainable params = `1.62%`), assistant-only cross-entropy loss masking (`-100` on system/user prompt tokens), `max_seq_length=4096`, effective batch size `16` (`2 x 8`), `lr=1.5e-4` cosine schedule, `2` epochs (`224` steps, best checkpoint selected by `eval_loss = 0.7130` at step `180`, total training time `3766.3s`).
- **Quantization** ([quantize_gguf.py](quantize_gguf.py)): Merged LoRA cleanly in `bfloat16` (`merge_and_unload()`), converted to BF16 GGUF (`7.50 GiB`) via `ggml-org/llama.cpp`, computed an importance matrix (`llama-imatrix` over 12 calibration chunks of git-diff + JSON ChatML prompts), and quantized to **`Q4_K_M` (`2.33 GiB`)**.

### Pre- vs Post-Fine-Tuning Evaluation (60 Held-Out Samples, Unconstrained Greedy Decoding)

Full machine-readable report: [eval_metrics.json](eval_metrics.json).

| Metric | Baseline (`Qwen3-4B-Instruct-2507`) | Fine-Tuned (`BF16 LoRA`) | Delta |
|---|---:|---:|---:|
| `all` Commit Type Accuracy | 30.0% | **93.3%** | **+63.3%** |
| `all` Header Format Compliance | 86.7% | **100.0%** | **+13.3%** |
| `grouped` Exact File Coverage | 33.3% | **66.7%** | **+33.3%** |
| `grouped` Pairwise Grouping F1 | 0.3346 | **0.6073** | **+0.2727** |
| Unconstrained JSON / Schema Valid Rate | 73.3% | **83.3%** | **+10.0%** |

At runtime, Ollama's `format: "json"` grammar enforces 100% syntactic JSON validity while preserving the fine-tuned causal key order (`files -> type -> scope -> subject -> body`) without alphabetical schema reordering, and `git-commit.py` adds deterministic normalization, path validation, and completeness recovery so every changed file is guaranteed to be committed cleanly.

## 4. Reproducing & Importing Locally

### Run Pipeline on Colab (`google-colab-cli`)
```bash
COLAB="colab --config /tmp/dotfiles-colab-sessions.json --auth=adc"
$COLAB new -s dotfiles-commit-ft --gpu A100   # or --gpu L4 / --gpu T4
$COLAB install -s dotfiles-commit-ft peft accelerate bitsandbytes datasets gguf sentencepiece protobuf
$COLAB ssh -s dotfiles-commit-ft -- 'uv pip install --system --upgrade torchao' </dev/null
$COLAB exec -s dotfiles-commit-ft --timeout 900 -f scripts/git_commit_model/build_dataset.py
$COLAB exec -s dotfiles-commit-ft --timeout 900 -f scripts/git_commit_model/train_and_eval.py
$COLAB exec -s dotfiles-commit-ft --timeout 900 -f scripts/git_commit_model/quantize_gguf.py
mkdir -p ~/.local/share/models/gguf/dotfiles-git-commit
$COLAB download -s dotfiles-commit-ft /content/dotfiles-git-commit-q4_k_m.gguf \
  ~/.local/share/models/gguf/dotfiles-git-commit/dotfiles-git-commit-q4_k_m.gguf
$COLAB stop -s dotfiles-commit-ft
```

### Register in Local Ollama (`127.0.0.1:11434`)
```bash
OLLAMA_HOST=127.0.0.1:11434 ollama create dotfiles-git-commit:q4_k_m \
  -f scripts/git_commit_model/Modelfile
OLLAMA_HOST=127.0.0.1:11434 ollama cp dotfiles-git-commit:q4_k_m dotfiles-git-commit:latest
```
