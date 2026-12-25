#!/usr/bin/env python3
"""Benchmark a local GGUF model on the held-out Kite Tier-1.5 eval set via llama-server.

Measures:
  - Action exact/semantic match accuracy (on actionable computer-use cases)
  - Defer accuracy & false-action rate (on summaries, Q&A, vision, unsafe cases)
  - Latency with & without the <0.2ms eligibility gate (p50, p95, mean)
  - GPU VRAM delta while running alongside Superwhisper
  - Speedup vs historical Kite Luna/Terra latencies
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kite.brain.tier15_schema import (  # noqa: E402
    GBNF_GRAMMAR,
    SYSTEM_PROMPT,
    is_tier15_eligible,
    validate_tier15_action,
)


def gpu_used_mib() -> int:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            text=True,
        ).strip()
        return int(out.splitlines()[0])
    except Exception:
        return -1


def semantic_match(pred: list, gold: list) -> bool:
    """Exact match, with minor tolerance on scroll magnitude and app/url casing."""
    if pred == gold:
        return True
    if not isinstance(pred, list) or not isinstance(gold, list) or not pred or not gold:
        return False
    if pred[0] != gold[0]:
        return False
    op = gold[0]
    if op == "scroll" and len(pred) == 3 and len(gold) == 3:
        return pred[1] == gold[1]
    if op == "app" and len(pred) == 4 and len(gold) == 4:
        return (
            str(pred[1]).casefold() == str(gold[1]).casefold()
            and pred[2] == gold[2]
            and pred[3] == gold[3]
        )
    if op == "url" and len(pred) == 4 and len(gold) == 4:
        return (
            str(pred[1]).rstrip("/").casefold() == str(gold[1]).rstrip("/").casefold()
            and pred[2] == gold[2]
            and pred[3] == gold[3]
        )
    if op == "batch" and len(pred) == 2 and len(gold) == 2 and len(pred[1]) == len(gold[1]):
        return all(semantic_match(p, g) for p, g in zip(pred[1], gold[1]))
    return False


def call_llama(port: int, user_content: str) -> tuple[str, float]:
    # Qwen3 chat template with thinking disabled (<think>\n\n</think>\n)
    prompt = (
        f"<|im_start|>system\n{SYSTEM_PROMPT}<|im_end|>\n"
        f"<|im_start|>user\n{user_content}<|im_end|>\n"
        f"<|im_start|>assistant\n<think>\n\n</think>\n"
    )
    body = json.dumps({
        "prompt": prompt,
        "n_predict": 48,
        "temperature": 0.0,
        "top_k": 1,
        "grammar": GBNF_GRAMMAR,
        "cache_prompt": True,
        "stop": ["<|im_end|>", "\n"],
    }).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/completion",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=3) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    ms = (time.perf_counter() - t0) * 1000.0
    return (data.get("content") or "").strip(), ms


def historical_cloud_latencies() -> dict[str, float]:
    terra_ms, luna_ms = [], []
    for p in sorted(glob.glob(str(Path.home() / ".local/share/kite/sessions/*.jsonl"))):
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                d = json.loads(line)
                if not d.get("ok"):
                    continue
                lat = float(d.get("latency_ms") or 0)
                if lat <= 0:
                    continue
                if d.get("tier") == "terra":
                    terra_ms.append(lat)
                elif d.get("tier") == "luna":
                    luna_ms.append(lat)
    return {
        "terra_p50_ms": round(statistics.median(terra_ms), 1) if terra_ms else 0.0,
        "luna_p50_ms": round(statistics.median(luna_ms), 1) if luna_ms else 0.0,
        "terra_n": len(terra_ms),
        "luna_n": len(luna_ms),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True, help="Path to GGUF model")
    ap.add_argument("--eval", default=str(ROOT / "ml/data/tier15_eval.jsonl"))
    ap.add_argument("--port", type=int, default=18791)
    ap.add_argument("--limit", type=int, default=0, help="0 = full eval set")
    ap.add_argument("--label", default="model")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    llama_bin = os.path.expanduser("~/.local/bin/llama-server")
    dev_args: list[str] = []
    try:
        devs = subprocess.check_output([llama_bin, "--list-devices"], text=True, timeout=5)
        for line in devs.splitlines():
            if "NVIDIA" in line.upper() and ":" in line:
                dev_args = ["--device", line.strip().split(":", 1)[0].strip()]
                break
    except Exception:
        pass
    vram_before = gpu_used_mib()
    proc = subprocess.Popen(
        [
            llama_bin,
            "-m", args.model,
            *dev_args,
            "--host", "127.0.0.1",
            "--port", str(args.port),
            "-ngl", "99",
            "-c", "2048",
            "-np", "1",
            "--no-webui",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        # Wait for health
        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{args.port}/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                if proc.poll() is not None:
                    err = (proc.stderr.read() or b"").decode(errors="replace")
                    raise RuntimeError(f"llama-server exited early:\n{err[-1500:]}")
                time.sleep(0.25)
        else:
            raise TimeoutError("llama-server did not become healthy")

        vram_loaded = gpu_used_mib()

        rows = [json.loads(line) for line in Path(args.eval).read_text(encoding="utf-8").splitlines() if line.strip()]
        if args.limit > 0:
            rows = rows[: args.limit]

        # Warmup KV prefix cache (3 calls)
        for r in rows[:3]:
            call_llama(args.port, r["messages"][1]["content"])

        action_total = action_ok = 0
        defer_total = defer_ok = false_actions = 0
        gate_skipped_defers = 0
        gate_skipped_actions = 0
        valid_json = 0
        model_latencies: list[float] = []
        e2e_latencies: list[float] = []
        failures: list[dict] = []

        for idx, r in enumerate(rows, 1):
            if idx % 50 == 0:
                print(f"[{args.label}] {idx}/{len(rows)} ...", file=sys.stderr, flush=True)
            user_str = r["messages"][1]["content"]
            gold = json.loads(r["messages"][2]["content"])
            req_text = json.loads(user_str)["req"]
            is_defer = gold == ["defer", "luna"]

            t0 = time.perf_counter()
            eligible = is_tier15_eligible(req_text)
            if not eligible:
                pred = ["defer", "luna"]
                e2e_ms = (time.perf_counter() - t0) * 1000.0
                if is_defer:
                    gate_skipped_defers += 1
                else:
                    gate_skipped_actions += 1
                valid_json += 1
            else:
                try:
                    raw, call_ms = call_llama(args.port, user_str)
                except Exception:
                    raw, call_ms = '["defer","luna"]', 5000.0
                model_latencies.append(call_ms)
                e2e_ms = (time.perf_counter() - t0) * 1000.0
                try:
                    pred = json.loads(raw)
                    if validate_tier15_action(pred):
                        valid_json += 1
                    else:
                        pred = ["defer", "luna"]
                except Exception:
                    pred = ["defer", "luna"]

            e2e_latencies.append(e2e_ms)
            if is_defer:
                defer_total += 1
                if pred == ["defer", "luna"]:
                    defer_ok += 1
                else:
                    false_actions += 1
                    failures.append({"req": req_text, "gold": gold, "pred": pred, "cat": r["category"]})
            else:
                action_total += 1
                if semantic_match(pred, gold):
                    action_ok += 1
                else:
                    failures.append({"req": req_text, "gold": gold, "pred": pred, "cat": r["category"]})

        cloud = historical_cloud_latencies()
        p50_model = round(statistics.median(model_latencies), 1) if model_latencies else 0.0
        p95_model = round(sorted(model_latencies)[int(0.95 * len(model_latencies))], 1) if model_latencies else 0.0
        p50_e2e = round(statistics.median(e2e_latencies), 1) if e2e_latencies else 0.0
        speedup_vs_luna = round(cloud["luna_p50_ms"] / p50_model, 1) if p50_model > 0 and cloud["luna_p50_ms"] else 0.0
        speedup_vs_terra = round(cloud["terra_p50_ms"] / p50_model, 1) if p50_model > 0 and cloud["terra_p50_ms"] else 0.0

        summary = {
            "label": args.label,
            "model": args.model,
            "n_eval": len(rows),
            "action_accuracy_pct": round(100.0 * action_ok / max(1, action_total), 2),
            "action_ok": f"{action_ok}/{action_total}",
            "defer_accuracy_pct": round(100.0 * defer_ok / max(1, defer_total), 2),
            "false_action_rate_pct": round(100.0 * false_actions / max(1, defer_total), 2),
            "gate_skipped_defers": f"{gate_skipped_defers}/{defer_total}",
            "gate_skipped_actions": f"{gate_skipped_actions}/{action_total}",
            "valid_json_pct": round(100.0 * valid_json / max(1, len(rows)), 2),
            "model_p50_ms": p50_model,
            "model_p95_ms": p95_model,
            "e2e_p50_ms": p50_e2e,
            "vram_before_mib": vram_before,
            "vram_loaded_mib": vram_loaded,
            "vram_delta_mib": vram_loaded - vram_before if vram_before >= 0 and vram_loaded >= 0 else -1,
            "cloud_reference": cloud,
            "speedup_vs_luna": f"{speedup_vs_luna}x",
            "speedup_vs_terra": f"{speedup_vs_terra}x",
            "sample_failures": failures[:12],
        }
        print(json.dumps(summary, indent=2))
        if args.out:
            Path(args.out).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
