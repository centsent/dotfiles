#!/usr/bin/env python3
"""Fine-tune Qwen/Qwen3-4B-Instruct-2507 with LoRA on Colab and evaluate pre vs post."""

from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import re
import time
from typing import Any

import torch
from torch.utils.data import Dataset
from peft import LoraConfig, PeftModel, get_peft_model, prepare_model_for_kbit_training
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    BitsAndBytesConfig,
    Trainer,
    TrainingArguments,
)

BASE_MODEL = "Qwen/Qwen3-4B-Instruct-2507"
DATA_DIR = Path("/content/data")
OUTPUT_DIR = Path("/content/checkpoints")
ADAPTER_DIR = Path("/content/lora_adapter")
MERGED_DIR = Path("/content/merged_hf")
METRICS_PATH = Path("/content/eval_metrics.json")

MAX_SEQ_LENGTH = 4096
EVAL_PER_MODE = 30  # 30 `all` + 30 `grouped` = 60 held-out eval examples
SEED = 42

COMMIT_TYPES = {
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
}


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def strip_code_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    return text


def pair_f1(pred_groups: list[list[str]], gold_groups: list[list[str]]) -> float:
    """Compute pairwise co-grouping F1 over input files (handles K=1 cleanly)."""
    gold_files = {f for g in gold_groups for f in g}
    if len(gold_files) <= 1:
        pred_files = {f for g in pred_groups for f in g}
        return 1.0 if pred_files == gold_files and len(pred_groups) == 1 else 0.0

    def pairs(groups: list[list[str]]) -> set[tuple[str, str]]:
        out: set[tuple[str, str]] = set()
        for g in groups:
            uniq = sorted(set(g) & gold_files)
            for i in range(len(uniq)):
                for j in range(i + 1, len(uniq)):
                    out.add((uniq[i], uniq[j]))
        return out

    p_pairs = pairs(pred_groups)
    g_pairs = pairs(gold_groups)
    if not p_pairs and not g_pairs:
        # Every file belongs to its own singleton commit in both pred and gold.
        pred_set = [f for g in pred_groups for f in g]
        return 1.0 if set(pred_set) == gold_files and len(pred_set) == len(gold_files) else 0.0
    tp = len(p_pairs & g_pairs)
    if tp == 0:
        return 0.0
    prec = tp / len(p_pairs) if p_pairs else 0.0
    rec = tp / len(g_pairs) if g_pairs else 0.0
    return 2 * prec * rec / (prec + rec)


@torch.inference_mode()
def evaluate_model(
    model: Any,
    tokenizer: Any,
    val_rows: list[dict[str, Any]],
    tag: str,
) -> dict[str, Any]:
    model.eval()
    all_rows = [r for r in val_rows if r["mode"] == "all"][:EVAL_PER_MODE]
    grp_rows = [r for r in val_rows if r["mode"] == "grouped"][:EVAL_PER_MODE]
    subset = all_rows + grp_rows

    json_ok = 0
    schema_ok = 0
    all_type_ok = 0
    all_header_ok = 0
    grp_exact_cov = 0
    grp_f1_scores: list[float] = []
    samples_preview: list[dict[str, Any]] = []

    eos_ids = sorted(
        {
            tid
            for tid in [
                tokenizer.eos_token_id,
                tokenizer.convert_tokens_to_ids("<|im_end|>"),
                tokenizer.convert_tokens_to_ids("<|endoftext|>"),
            ]
            if isinstance(tid, int) and tid >= 0
        }
    )

    t0 = time.time()
    batch_size = 12
    orig_side = tokenizer.padding_side
    tokenizer.padding_side = "left"
    try:
        for start in range(0, len(subset), batch_size):
            batch = subset[start : start + batch_size]
            prompt_texts = [
                tokenizer.apply_chat_template(
                    row["messages"][:2], tokenize=False, add_generation_prompt=True
                )
                for row in batch
            ]
            inputs = tokenizer(
                prompt_texts,
                return_tensors="pt",
                padding=True,
                truncation=True,
                max_length=MAX_SEQ_LENGTH - 450,
            ).to(model.device)
            gen = model.generate(
                **inputs,
                max_new_tokens=420,
                do_sample=False,
                pad_token_id=tokenizer.pad_token_id,
                eos_token_id=eos_ids,
            )
            prompt_width = inputs["input_ids"].shape[1]
            for j, row in enumerate(batch):
                idx = start + j
                new_tokens = gen[j][prompt_width:]
                raw_out = tokenizer.decode(new_tokens, skip_special_tokens=True)
                cleaned = strip_code_fences(raw_out)

                parsed = None
                try:
                    parsed = json.loads(cleaned)
                    json_ok += 1
                except json.JSONDecodeError:
                    parsed = None

                mode = row["mode"]
                gold = row["meta"]["target"]
                if mode == "all":
                    if isinstance(parsed, dict) and set(parsed.keys()) >= {
                        "type",
                        "scope",
                        "subject",
                        "body",
                    }:
                        if parsed.get("type") in COMMIT_TYPES and isinstance(
                            parsed.get("subject"), str
                        ):
                            schema_ok += 1
                            subj = parsed["subject"].strip()
                            if (
                                5 <= len(subj) <= 72
                                and not subj.endswith(".")
                                and "(#" not in subj
                            ):
                                all_header_ok += 1
                            if parsed["type"] == gold["type"]:
                                all_type_ok += 1
                else:
                    gold_files = set(row["meta"]["files"])
                    gold_groups = [c["files"] for c in gold["commits"]]
                    if (
                        isinstance(parsed, dict)
                        and isinstance(parsed.get("commits"), list)
                        and len(parsed["commits"]) >= 1
                        and all(
                            isinstance(c, dict)
                            and isinstance(c.get("files"), list)
                            and len(c["files"]) >= 1
                            and c.get("type") in COMMIT_TYPES
                            and isinstance(c.get("subject"), str)
                            for c in parsed["commits"]
                        )
                    ):
                        schema_ok += 1
                        pred_groups = [c["files"] for c in parsed["commits"]]
                        flat_pred = [f for g in pred_groups for f in g]
                        if len(flat_pred) == len(gold_files) and set(flat_pred) == gold_files:
                            grp_exact_cov += 1
                        grp_f1_scores.append(pair_f1(pred_groups, gold_groups))
                    else:
                        grp_f1_scores.append(0.0)

                if idx in (0, 1, len(all_rows), len(all_rows) + 1):
                    samples_preview.append(
                        {
                            "mode": mode,
                            "gold": gold,
                            "pred_raw": cleaned[:600],
                        }
                    )
            print(
                f"  [{tag}] evaluated {min(start + batch_size, len(subset))}/{len(subset)}...",
                flush=True,
            )
    finally:
        tokenizer.padding_side = orig_side

    elapsed = time.time() - t0
    metrics = {
        "tag": tag,
        "num_eval_total": len(subset),
        "num_eval_all": len(all_rows),
        "num_eval_grouped": len(grp_rows),
        "json_valid_rate": round(json_ok / max(1, len(subset)), 4),
        "schema_valid_rate": round(schema_ok / max(1, len(subset)), 4),
        "all_type_accuracy": round(all_type_ok / max(1, len(all_rows)), 4),
        "all_header_format_rate": round(all_header_ok / max(1, len(all_rows)), 4),
        "grouped_exact_coverage_rate": round(grp_exact_cov / max(1, len(grp_rows)), 4),
        "grouped_pair_f1": round(sum(grp_f1_scores) / max(1, len(grp_f1_scores)), 4),
        "eval_seconds": round(elapsed, 1),
        "samples_preview": samples_preview,
    }
    print(f"[{tag}] Eval metrics:", json.dumps({k: v for k, v in metrics.items() if k != "samples_preview"}, indent=2))
    return metrics


class AssistantOnlySFTDataset(Dataset):
    """Tokenize ChatML messages and mask prompt tokens (-100) in labels."""

    def __init__(self, rows: list[dict[str, Any]], tokenizer: Any, max_length: int) -> None:
        self.samples: list[dict[str, list[int]]] = []
        skipped = 0
        for row in rows:
            msgs = row["messages"]
            prompt_text = tokenizer.apply_chat_template(
                msgs[:-1], tokenize=False, add_generation_prompt=True
            )
            prompt_ids = tokenizer(prompt_text, add_special_tokens=False)["input_ids"]
            full_text = tokenizer.apply_chat_template(
                msgs, tokenize=False, add_generation_prompt=False
            )
            full_ids = tokenizer(full_text, add_special_tokens=False)["input_ids"]
            if len(full_ids) > max_length or len(prompt_ids) >= len(full_ids) - 4:
                skipped += 1
                continue
            labels = [-100] * len(prompt_ids) + full_ids[len(prompt_ids) :]
            assert len(labels) == len(full_ids)
            self.samples.append(
                {
                    "input_ids": full_ids,
                    "attention_mask": [1] * len(full_ids),
                    "labels": labels,
                }
            )
        print(f"Tokenized {len(self.samples)} samples (skipped {skipped} > {max_length} tokens).")

    def __len__(self) -> int:
        return len(self.samples)

    def __getitem__(self, idx: int) -> dict[str, list[int]]:
        return self.samples[idx]


class DynamicPadCollator:
    def __init__(self, pad_token_id: int) -> None:
        self.pad_token_id = pad_token_id

    def __call__(self, features: list[dict[str, list[int]]]) -> dict[str, torch.Tensor]:
        max_len = max(len(f["input_ids"]) for f in features)
        # Align to multiple of 8 for CUDA tensor cores
        max_len = ((max_len + 7) // 8) * 8
        input_ids = []
        attention_mask = []
        labels = []
        for f in features:
            pad = max_len - len(f["input_ids"])
            input_ids.append(f["input_ids"] + [self.pad_token_id] * pad)
            attention_mask.append(f["attention_mask"] + [0] * pad)
            labels.append(f["labels"] + [-100] * pad)
        return {
            "input_ids": torch.tensor(input_ids, dtype=torch.long),
            "attention_mask": torch.tensor(attention_mask, dtype=torch.long),
            "labels": torch.tensor(labels, dtype=torch.long),
        }


def main() -> None:
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    torch.manual_seed(SEED)
    assert torch.cuda.is_available(), "CUDA GPU is required on Colab!"
    gpu_name = torch.cuda.get_device_name(0)
    vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024**3)
    use_bf16_lora = vram_gb >= 20.0 and torch.cuda.is_bf16_supported()
    print(f"GPU: {gpu_name} ({vram_gb:.1f} GiB) | mode={'BF16 LoRA' if use_bf16_lora else '4-bit QLoRA'}")

    train_rows = load_jsonl(DATA_DIR / "train.jsonl")
    val_rows = load_jsonl(DATA_DIR / "val.jsonl")

    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL, trust_remote_code=False)
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token

    if use_bf16_lora:
        model = AutoModelForCausalLM.from_pretrained(
            BASE_MODEL,
            dtype=torch.bfloat16,
            attn_implementation="sdpa",
            device_map="auto",
        )
    else:
        bnb_cfg = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.float16,
        )
        model = AutoModelForCausalLM.from_pretrained(
            BASE_MODEL,
            quantization_config=bnb_cfg,
            device_map="auto",
        )

    # 1. Baseline evaluation before fine-tuning (cached to speed up retries)
    baseline_cache = Path("/content/baseline_metrics.json")
    if baseline_cache.exists():
        baseline_metrics = json.loads(baseline_cache.read_text(encoding="utf-8"))
        print("[baseline] Loaded cached metrics from", baseline_cache, flush=True)
    else:
        baseline_metrics = evaluate_model(model, tokenizer, val_rows, tag="baseline")
        baseline_cache.write_text(json.dumps(baseline_metrics, indent=2), encoding="utf-8")
    gc.collect()
    torch.cuda.empty_cache()

    # 2. Configure LoRA
    model.config.use_cache = False
    if not use_bf16_lora:
        model = prepare_model_for_kbit_training(model)

    lora_cfg = LoraConfig(
        r=32,
        lora_alpha=64,
        lora_dropout=0.05,
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=[
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ],
    )
    model = get_peft_model(model, lora_cfg)
    model.print_trainable_parameters()

    train_ds = AssistantOnlySFTDataset(train_rows, tokenizer, MAX_SEQ_LENGTH)
    val_ds = AssistantOnlySFTDataset(val_rows, tokenizer, MAX_SEQ_LENGTH)

    per_device_bs = 1 if vram_gb < 20.0 else 2
    grad_accum = max(1, 16 // per_device_bs)
    num_epochs = 2
    steps_per_epoch = max(1, len(train_ds) // (per_device_bs * grad_accum))
    total_steps = steps_per_epoch * num_epochs
    warmup_steps = max(5, int(total_steps * 0.06))

    train_args = TrainingArguments(
        output_dir=str(OUTPUT_DIR),
        num_train_epochs=num_epochs,
        per_device_train_batch_size=per_device_bs,
        per_device_eval_batch_size=per_device_bs,
        gradient_accumulation_steps=grad_accum,
        learning_rate=1.5e-4,
        lr_scheduler_type="cosine",
        warmup_steps=warmup_steps,
        weight_decay=0.01,
        max_grad_norm=1.0,
        bf16=use_bf16_lora,
        fp16=not use_bf16_lora,
        gradient_checkpointing=True,
        gradient_checkpointing_kwargs={"use_reentrant": False},
        optim="adamw_torch_fused" if use_bf16_lora else "paged_adamw_8bit",
        logging_steps=20,
        eval_strategy="steps",
        eval_steps=60,
        save_strategy="steps",
        save_steps=60,
        save_total_limit=2,
        load_best_model_at_end=True,
        metric_for_best_model="eval_loss",
        greater_is_better=False,
        dataloader_num_workers=2,
        seed=SEED,
        report_to="none",
    )

    trainer = Trainer(
        model=model,
        args=train_args,
        train_dataset=train_ds,
        eval_dataset=val_ds,
        data_collator=DynamicPadCollator(tokenizer.pad_token_id),
    )

    t_train_start = time.time()
    train_result = trainer.train()
    train_seconds = round(time.time() - t_train_start, 1)
    print(f"Training completed in {train_seconds}s: {train_result.metrics}")

    # Save LoRA adapter
    ADAPTER_DIR.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(ADAPTER_DIR))
    tokenizer.save_pretrained(str(ADAPTER_DIR))

    # 3. Post-finetune evaluation
    model.config.use_cache = True
    finetuned_metrics = evaluate_model(model, tokenizer, val_rows, tag="finetuned")

    loss_history = [
        entry
        for entry in trainer.state.log_history
        if "loss" in entry or "eval_loss" in entry
    ]
    report = {
        "base_model": BASE_MODEL,
        "gpu": gpu_name,
        "vram_gib": round(vram_gb, 2),
        "training_mode": "bf16_lora" if use_bf16_lora else "qlora_4bit",
        "train_samples": len(train_ds),
        "val_samples": len(val_ds),
        "epochs": num_epochs,
        "learning_rate": 1.5e-4,
        "lora_r": 32,
        "lora_alpha": 64,
        "train_seconds": train_seconds,
        "train_loss_final": round(float(train_result.training_loss), 4),
        "loss_history": loss_history,
        "baseline": baseline_metrics,
        "finetuned": finetuned_metrics,
    }
    METRICS_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Saved metrics report to {METRICS_PATH}")

    # 4. Merge LoRA into clean BF16 weights for GGUF conversion
    print("Merging LoRA adapter into BF16 weights...")
    MERGED_DIR.mkdir(parents=True, exist_ok=True)
    if use_bf16_lora:
        merged = model.merge_and_unload()
        merged.save_pretrained(str(MERGED_DIR), safe_serialization=True)
        tokenizer.save_pretrained(str(MERGED_DIR))
    else:
        del trainer
        del model
        gc.collect()
        torch.cuda.empty_cache()
        base = AutoModelForCausalLM.from_pretrained(
            BASE_MODEL, dtype=torch.bfloat16, device_map="cpu"
        )
        merged = PeftModel.from_pretrained(base, str(ADAPTER_DIR)).merge_and_unload()
        merged.save_pretrained(str(MERGED_DIR), safe_serialization=True)
        tokenizer.save_pretrained(str(MERGED_DIR))

    print(f"Merged BF16 model saved to {MERGED_DIR}")


if __name__ == "__main__":
    main()
