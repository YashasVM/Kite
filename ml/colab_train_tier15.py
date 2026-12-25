#!/usr/bin/env python3
"""Train Kite Tier-1.5 (Qwen3-1.7B BF16 LoRA) on Google Colab L4 and export Q4_K_M GGUF.

Expected runtime on Colab L4: ~10-15 minutes (~1-2 compute units).
Inputs on VM:
  /content/tier15_train.jsonl
  /content/tier15_eval.jsonl
Output on VM:
  /content/kite-tier15-qwen3-1.7b-q4_k_m.gguf
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

t_start = time.time()


def run(cmd: list[str], **kwargs):
    print(f"\n>>> {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, check=True, **kwargs)


# 1. Install minimal dependencies (only if missing)
try:
    import peft  # noqa: F401
    import gguf  # noqa: F401
except ImportError:
    run([
        sys.executable, "-m", "pip", "install", "-q", "-U",
        "transformers>=4.51.0", "peft>=0.14.0", "accelerate>=1.2.0",
        "datasets>=3.0.0", "sentencepiece", "protobuf", "gguf",
    ])

import torch  # noqa: E402
from peft import LoraConfig, get_peft_model  # noqa: E402
from torch.utils.data import Dataset  # noqa: E402
from transformers import (  # noqa: E402
    AutoModelForCausalLM,
    AutoTokenizer,
    Trainer,
    TrainingArguments,
)

print(f"PyTorch {torch.__version__}, CUDA available: {torch.cuda.is_available()}", flush=True)
if torch.cuda.is_available():
    print(f"GPU: {torch.cuda.get_device_name(0)} ({torch.cuda.get_device_properties(0).total_memory / 1e9:.1f} GB)", flush=True)

MODEL_ID = "Qwen/Qwen3-1.7B"
TRAIN_PATH = Path("/content/tier15_train.jsonl")
EVAL_PATH = Path("/content/tier15_eval.jsonl")
OUT_DIR = Path("/content/tier15_lora_ckpt")
MERGED_DIR = Path("/content/tier15_merged")
F16_GGUF = Path("/content/kite-tier15-qwen3-1.7b-f16.gguf")
Q4_GGUF = Path("/content/kite-tier15-qwen3-1.7b-q4_k_m.gguf")
MAX_LEN = 768

tokenizer = AutoTokenizer.from_pretrained(MODEL_ID)
if tokenizer.pad_token_id is None:
    tokenizer.pad_token = tokenizer.eos_token


def build_prompt_and_target(row: dict) -> tuple[str, str]:
    msgs = row["messages"]
    sys_c = msgs[0]["content"]
    usr_c = msgs[1]["content"]
    ast_c = msgs[2]["content"]
    prompt = (
        f"<|im_start|>system\n{sys_c}<|im_end|>\n"
        f"<|im_start|>user\n{usr_c}<|im_end|>\n"
        f"<|im_start|>assistant\n<think>\n\n</think>\n"
    )
    target = f"{ast_c}<|im_end|>"
    return prompt, target


class AssistantOnlyDataset(Dataset):
    def __init__(self, path: Path):
        self.samples = []
        skipped = 0
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            prompt, target = build_prompt_and_target(row)
            p_ids = tokenizer(prompt, add_special_tokens=False)["input_ids"]
            t_ids = tokenizer(target, add_special_tokens=False)["input_ids"]
            input_ids = p_ids + t_ids
            if len(input_ids) > MAX_LEN:
                skipped += 1
                continue
            labels = [-100] * len(p_ids) + t_ids
            self.samples.append((input_ids, labels))
        print(f"Loaded {len(self.samples)} samples from {path.name} (skipped {skipped} > {MAX_LEN} tok)", flush=True)

    def __len__(self):
        return len(self.samples)

    def __getitem__(self, idx):
        input_ids, labels = self.samples[idx]
        return {
            "input_ids": input_ids,
            "labels": labels,
            "attention_mask": [1] * len(input_ids),
        }


def collate_fn(batch: list[dict]) -> dict[str, torch.Tensor]:
    max_len = max(len(x["input_ids"]) for x in batch)
    pad_id = tokenizer.pad_token_id
    input_ids, labels, attn = [], [], []
    for x in batch:
        pad = max_len - len(x["input_ids"])
        input_ids.append(x["input_ids"] + [pad_id] * pad)
        labels.append(x["labels"] + [-100] * pad)
        attn.append(x["attention_mask"] + [0] * pad)
    return {
        "input_ids": torch.tensor(input_ids, dtype=torch.long),
        "labels": torch.tensor(labels, dtype=torch.long),
        "attention_mask": torch.tensor(attn, dtype=torch.long),
    }


train_ds = AssistantOnlyDataset(TRAIN_PATH)
eval_ds = AssistantOnlyDataset(EVAL_PATH)

use_bf16 = torch.cuda.is_available() and torch.cuda.get_device_capability()[0] >= 8
dtype = torch.bfloat16 if use_bf16 else torch.float16
print(f"Precision: {'bf16' if use_bf16 else 'fp16'} (cc={torch.cuda.get_device_capability() if torch.cuda.is_available() else 'cpu'})", flush=True)

model = AutoModelForCausalLM.from_pretrained(
    MODEL_ID,
    torch_dtype=dtype,
    device_map="auto",
)
model.config.use_cache = False

lora_cfg = LoraConfig(
    r=16,
    lora_alpha=32,
    lora_dropout=0.05,
    bias="none",
    task_type="CAUSAL_LM",
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
)
model = get_peft_model(model, lora_cfg)
model.print_trainable_parameters()

training_args = TrainingArguments(
    output_dir=str(OUT_DIR),
    num_train_epochs=2,
    per_device_train_batch_size=8 if use_bf16 else 4,
    per_device_eval_batch_size=8 if use_bf16 else 4,
    gradient_accumulation_steps=4 if use_bf16 else 8,
    learning_rate=2e-4,
    lr_scheduler_type="cosine",
    warmup_steps=20,
    weight_decay=0.01,
    bf16=use_bf16,
    fp16=not use_bf16,
    gradient_checkpointing=True,
    gradient_checkpointing_kwargs={"use_reentrant": False},
    logging_steps=25,
    eval_strategy="steps",
    eval_steps=125,
    save_strategy="steps",
    save_steps=125,
    save_total_limit=2,
    load_best_model_at_end=True,
    metric_for_best_model="eval_loss",
    report_to="none",
    dataloader_num_workers=2,
)

trainer = Trainer(
    model=model,
    args=training_args,
    train_dataset=train_ds,
    eval_dataset=eval_ds,
    data_collator=collate_fn,
)

print("\n=== Starting BF16 LoRA training ===", flush=True)
train_result = trainer.train()
print("Train metrics:", train_result.metrics, flush=True)
eval_metrics = trainer.evaluate()
print("Best eval metrics:", eval_metrics, flush=True)

# Merge LoRA into base model
print("\n=== Merging LoRA adapter into BF16 base ===", flush=True)
merged = model.merge_and_unload()
merged.save_pretrained(str(MERGED_DIR), safe_serialization=True)
tokenizer.save_pretrained(str(MERGED_DIR))

del trainer, model, merged
torch.cuda.empty_cache()

# Convert to F16 GGUF and quantize to Q4_K_M
print("\n=== Exporting Q4_K_M GGUF ===", flush=True)
llama_repo = Path("/content/llama.cpp")
if not llama_repo.exists():
    run(["git", "clone", "--depth", "1", "https://github.com/ggml-org/llama.cpp.git", str(llama_repo)])

run([
    sys.executable,
    str(llama_repo / "convert_hf_to_gguf.py"),
    str(MERGED_DIR),
    "--outfile", str(F16_GGUF),
    "--outtype", "f16",
])

# Download prebuilt llama-quantize binary (fast, avoids compiling)
llama_bin_dir = Path("/content/llama-bin")
llama_bin_dir.mkdir(exist_ok=True)
tar_path = Path("/content/llama-cpu.tar.gz")
run([
    "curl", "-sL",
    "https://github.com/ggml-org/llama.cpp/releases/download/b13708/llama-b13708-bin-ubuntu-vulkan-x64.tar.gz",
    "-o", str(tar_path),
])
run(["tar", "-xzf", str(tar_path), "-C", str(llama_bin_dir), "--strip-components=1"])

env = os.environ.copy()
env["LD_LIBRARY_PATH"] = f"{llama_bin_dir}:{env.get('LD_LIBRARY_PATH', '')}"
run([str(llama_bin_dir / "llama-quantize"), str(F16_GGUF), str(Q4_GGUF), "Q4_K_M"], env=env)

# Clean up large F16 intermediate
F16_GGUF.unlink(missing_ok=True)

elapsed_min = (time.time() - t_start) / 60.0
size_mb = Q4_GGUF.stat().st_size / (1024 * 1024)
print(f"\nDONE in {elapsed_min:.1f} min! Exported {Q4_GGUF} ({size_mb:.1f} MB)", flush=True)
