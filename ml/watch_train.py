#!/usr/bin/env python3
"""Live terminal progress bar for Kite Tier-1.5 Colab training."""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

DEFAULT_LOG = Path(
    "/home/yvm/.t3/userdata/providers/antigravity/"
    "ac0a3dfd6dddb20962cecff6ee5fe65e19d3923be20e52c5ab52ff877f7e4c32/"
    "antigravity-acp/brain/2c21d76d-ca24-4d40-b0b8-70fc2686fc9d/"
    ".system_generated/tasks/task-261.log"
)

STEP_RE = re.compile(
    r"\[\s*(\d+)/(\d+)\s+([0-9:]+)\s*<\s*([0-9:]+),\s*([0-9.]+)\s*it/s,\s*Epoch\s*([0-9.]+)/([0-9.]+)\]"
)


def parse_log(path: Path) -> dict:
    if not path.is_file():
        return {"status": "waiting", "step": 0, "total": 376}
    text = path.read_text(encoding="utf-8", errors="replace")
    matches = STEP_RE.findall(text)
    done = "DONE in " in text
    merging = "Merging LoRA adapter" in text
    exporting = "Exporting Q4_K_M GGUF" in text
    if done:
        stage = "DONE (GGUF exported)"
    elif exporting:
        stage = "Exporting & quantizing Q4_K_M GGUF"
    elif merging:
        stage = "Merging LoRA into base model"
    elif matches:
        stage = "Training Qwen3-1.7B LoRA on Colab Tesla T4 (FP16)"
    else:
        stage = "Starting..."

    if matches:
        step, total, elapsed, eta, rate, ep, ep_tot = matches[-1]
        return {
            "stage": stage,
            "step": int(step),
            "total": int(total),
            "elapsed": elapsed,
            "eta": eta,
            "rate": float(rate),
            "epoch": float(ep),
            "epochs": float(ep_tot),
            "done": done,
        }
    return {"stage": stage, "step": 0, "total": 376, "elapsed": "00:00", "eta": "--:--", "rate": 0.0, "epoch": 0.0, "epochs": 2.0, "done": done}


def render_bar(info: dict, width: int = 36) -> str:
    step, total = info["step"], max(1, info["total"])
    pct = min(100.0, 100.0 * step / total)
    filled = int(round(width * pct / 100.0))
    bar = "█" * filled + "░" * (width - filled)
    return (
        f"\033[1mKite Tier-1.5\033[0m · {info['stage']}\n"
        f"  [{bar}] \033[1;36m{pct:5.1f}%\033[0m  "
        f"step {step}/{total} (epoch {info['epoch']:.2f}/{info['epochs']:.0f})\n"
        f"  elapsed {info['elapsed']} · ETA {info['eta']} · {info['rate']:.2f} it/s · est. ~1.9 / 200 CU\n"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", type=Path, default=DEFAULT_LOG)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=float, default=3.0)
    args = ap.parse_args()

    if args.once:
        print(render_bar(parse_log(args.log)), end="")
        return 0

    try:
        while True:
            info = parse_log(args.log)
            sys.stdout.write("\033[2J\033[H" + render_bar(info) + "\n  (Ctrl+C to close)\n")
            sys.stdout.flush()
            if info.get("done"):
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
