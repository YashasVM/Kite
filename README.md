# Skydive

Ultra-low-latency, open-source voice & vision computer-use assistant for **Hyprland / Omarchy Linux**.

## Highlights
- **Tier-0 / Tier-1 Local Hyprland IPC (~2–10 ms):** Direct `.socket.sock` / `.socket2.sock` IPC for Hyprland 0.57.2 Lua, live window/monitor cache, `.desktop` app index, and phonetic/homophone voice normalization.
- **On-Device Voice Pipeline:** Pre-opened 16 kHz mic ring buffer (200 ms pre-roll), Silero VAD (`vad-v2.onnx`), warm 6-thread `parakeet:v3` INT8 ASR, real-time partial transcription, wake-word gating in hands-free mode, and patient pause tolerance.
- **Portal-Free Vision & Semantic UI:** Native-scale `grim` capture + 960×540 JPEG (~23 ms), on-demand high-res crops, live AT-SPI accessibility tree (`e1..e40`), Zen Browser tab/history inspection, and native Wayland virtual pointer/drag + `wtype` input.
- **Agentic LLM Brain (`gpt-6.1-terra` / `gpt-6.3-astra`):** Warm `codex app-server` pool with automatic multi-account round-robin + failover, rolling conversational memory, mid-task voice steering, spoken/HUD safety confirmation for destructive shell commands, and structured JSONL session recording.
- **Native Quickshell Floating HUD:** Fixed transparent Wayland layer-shell canvas with dynamic `Region` click-through mask, live 5-bar waveform, real-time transcript, scrollable answer card with Copy & Dismiss, and zero-noise quiet-by-default completions.

## Quick Start
```bash
# Start resident daemon + Quickshell HUD
./scripts/skydive-start.sh

# Enable hands-free listening (wake word: "Skydive")
skydive-ctl handsfree on

# Run a text command directly
skydive-ctl text "open Zen Browser on workspace 2"

# Inspect recorded session logs
skydive-ctl logs 10

# Stop daemon + HUD
skydive-ctl stop
```
