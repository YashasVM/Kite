<p align="center">
  <img src="assets/skydive-hero.png" alt="Skydive — Talk, It Acts. Voice & Vision Desktop Agent for Hyprland Linux" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/YashasVM/Skydive/releases/latest"><img src="https://img.shields.io/github/v/release/YashasVM/Skydive?style=flat-square&color=38bdf8&labelColor=0d1320" alt="Latest Release" /></a>
  <img src="https://img.shields.io/badge/Hyprland-Wayland%20Native-34d399?style=flat-square&labelColor=0d1320" alt="Hyprland Wayland Native" />
  <img src="https://img.shields.io/badge/Audio-100%25%20On--Device-bae6fd?style=flat-square&labelColor=0d1320" alt="100% On-Device Audio" />
  <img src="https://img.shields.io/badge/Tests-202%20Passing-34d399?style=flat-square&labelColor=0d1320" alt="202 Tests Passing" />
</p>

<h1 align="center">Skydive</h1>

<p align="center">
  <b>Ultra-low-latency, open-source voice &amp; vision desktop assistant for Hyprland / Omarchy Linux.</b><br/>
  Talk naturally to control workspaces, apps, browsers, and shell commands — backed by on-device speech, native Wayland input, multi-step batching, and a minimal <b>Dynamic Island</b> floating HUD.
</p>

---

## Highlights

- **Apple Dynamic Island–Inspired Quickshell HUD**
  - Floating Skydive logo anchored cleanly beneath your top bar with click-through Wayland layer-shell masking.
  - **One-click Always-On Listening:** Click the logo to switch between gray with one arc (off) and glowing cyan with two arcs (on).
  - **Live 9-Band FFT Waveform:** Live 30 Hz voice spectrum analyzer (`80 Hz – 5.6 kHz`) with perceptual dB normalization — replaces the logo with a translucent waveform during voice capture.
  - **Live Activity Command Pill:** Pops up smoothly when running shell commands or multi-step tasks with a monochrome progress track, command preview, and one-click Stop.
  - **Atomic Confirmation Cards:** Destructive shell commands (`sudo`, `rm -rf`, `git push --force`, etc.) expand with the full unwrapped command and `Cancel` / `Run` controls tied to a single-use `confirm_id`.

- **Tier-0 / Tier-1 Local Hyprland Routing (~2–10 ms)**
  - Direct Hyprland `.socket.sock` / `.socket2.sock` IPC with live window & monitor caching and `.desktop` app indexing.
  - Natural conversational phrasing handled locally without an LLM round-trip (*"switch back to workspace 2"*, *"open up Chrome here"*, *"move window to workspace 3"*, volume/brightness/media controls).

- **On-Device Voice Pipeline (Zero Cloud Audio)**
  - Pre-opened 16 kHz mono ring buffer (200 ms pre-roll), Silero VAD (`vad-v2.onnx`), and warm 6-thread `parakeet:v3` INT8 ASR.
  - Speculative end-of-speech transcription overlapped with silence hangover and separated audio/state wire streams so microphone frames never clobber task UI state.

- **Portal-Free Vision, Semantic UI & Multi-Step Batching**
  - Fast `grim` screen capture (~23 ms), on-demand high-resolution crops, menu-prioritized AT-SPI accessibility snapshots (`MENU` / `MENU_ITEM` first), Zen Browser tab/history inspection, and native Wayland virtual pointer/keyboard input (`wtype` + virtual pointer).
  - Chains 2–5 predictable actions per turn, skips redundant verification screenshots on deterministic commands, and handles popup context menus (like *"Mute YouTube"*) with automatic compositor settle timing.

- **Warm Agentic Brain (`gpt-6.1-terra` / `gpt-6.3-astra`)**
  - Warm `codex app-server` pool with automatic multi-account round-robin and cooldown failover, rolling conversational memory, mid-task voice steering, and structured JSONL session traces.

---

## How It Works

<p align="center">
  <img src="assets/skydive-how-it-works.png" alt="How Skydive Works — From your voice to action in 4 simple steps" width="100%" />
</p>

1. **You Speak:** Click the floating logo once to turn listening on, say what you want naturally (*"Open Chrome here"*, *"Mute YouTube"*), and pause.
2. **Heard Locally:** Your PC transcribes your voice 100% on-device while the Dynamic Island waveform responds live — zero audio leaves your machine.
3. **Fast Lane or Smart Lane:** Simple commands (workspaces, apps, volume, brightness) run directly on Hyprland in **~3 ms**. Multi-step visual tasks look at your screen, chain actions together, and ask before running risky shell commands.
4. **Done & Ready:** The pill shows progress while working, fades quietly when finished, and stays ready until you click it off.

---

## Architecture

```mermaid
flowchart LR
    Mic["16 kHz Mic"] --> Voice["VoiceEngine\n(Silero VAD + Parakeet v3 + 9-Band FFT)"]
    Voice -->|Transcript + Origin| Daemon["SkydiveDaemon\n(Authoritative State Machine)"]
    Voice -->|30 Hz Audio Frames| HUD["Quickshell Dynamic Island HUD"]
    Daemon --> Router["Tier-0/1 Local Router\n(~2-10 ms)"]
    Router -->|Local Action| Hypr["Hyprland IPC + AppIndex"]
    Router -->|Complex / Visual Task| Brain["CodexBrainPool\n(Multi-Step Batching)"]
    Brain --> Vision["grim + AT-SPI + Wayland Input + Shell"]
    Daemon -->|State Snapshots| HUD
```

---

## Requirements

- **OS / Compositor:** Linux running **Hyprland** (tested on **Omarchy Linux** / Arch Linux)
- **Python:** 3.12 or 3.13
- **System tools:** `quickshell`, `grim`, `wtype`, `wpctl`, `brightnessctl` (optional), `codex` CLI (for Tier-2 agentic tasks)
- **Local voice models:**
  - Silero VAD: `~/.local/share/superwhisper/models/vad-v2.onnx`
  - Parakeet ASR: `~/.freefall/models/parakeet-tdt-0.6b-v3-int8`

---

## Installation

### AppImage on x86-64 Linux

The AppImage bundles Python, Silero VAD and English Zipformer. It uses the host's
Hyprland session, Quickshell, PortAudio, FUSE and desktop tools listed above.
To build from a Git checkout, install `uv`, `curl` and the official
[appimagetool AppImage](https://github.com/AppImage/appimagetool/releases)
as an executable named `appimagetool` on your PATH, then run:

```bash
./scripts/build-appimage.sh
./dist/Skydive.AppImage --install
```

For a downloaded build, run `chmod +x Skydive.AppImage` followed by
`./Skydive.AppImage --install`. This copies it to `~/Applications` and registers
the icon and launcher for your account. Search for **Skydive** to launch or
reopen it. Middle-click the logo to quit. Running the AppImage directly also works.

### Python installation

```bash
git clone https://github.com/YashasVM/Skydive.git
cd Skydive

python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Optionally symlink `skydive-ctl` into your `PATH`:

```bash
ln -sf "$(pwd)/scripts/skydive-ctl" ~/.local/bin/skydive-ctl
```

---

### Fast English speech recognition

For English commands on CPU, install the optional Zipformer model in the activated environment.
The daemon selects it when all four files and the English extra are present.
Set `SKYDIVE_ASR=parakeet` when starting Skydive to use multilingual recognition.

```bash
pip install -e '.[english]'
model_dir="$HOME/.local/share/skydive/models/zipformer-en-2023-06-26"
mkdir -p "$model_dir"
for file in tokens.txt {encoder,decoder,joiner}-epoch-99-avg-1.int8.onnx; do
  curl -fL "https://huggingface.co/csukuangfj/sherpa-onnx-zipformer-en-2023-06-26/resolve/main/$file" -o "$model_dir/$file.part" &&
    mv "$model_dir/$file.part" "$model_dir/$file" || break
done
```

## Quick Start

```bash
# Start the resident daemon and Dynamic Island HUD
./scripts/skydive-start.sh

# Check daemon, microphone, and account status
skydive-ctl status

# Send a text command directly
skydive-ctl text "open Zen Browser on workspace 2"

# Force the higher-capability Astra model for a complex request
skydive-ctl text --astra "inspect the open browser tabs and summarize them"

# Toggle hands-free listening from the CLI
skydive-ctl handsfree on
skydive-ctl handsfree off

# Inspect recent JSONL session traces
skydive-ctl logs 10

# Stop daemon + HUD cleanly
skydive-ctl stop
```

---

## HUD Controls

| Interaction | Action |
|---|---|
| **Left-click logo** | Toggle always-on listening **ON / OFF** |
| **Right-click logo** | One-shot click-to-speak (auto-submits when you pause) |
| **Middle-click logo** | Quit Skydive daemon & HUD |
| **Red stop square** | Emergency-stop active task & release held keys |
| **Cancel / Run** | Reject or approve a destructive shell command |

---

## Project Layout

```text
skydive/
├── daemon.py          # Unified asyncio daemon, state machine, confirmation & session recorder
├── protocol.py        # Typed contracts: HudEvent, HudAudioEvent, actions & snapshots
├── cli.py             # Control CLI (skydive-ctl)
├── voice/
│   ├── engine.py      # 16 kHz capture, Silero VAD, Parakeet ASR, 9-band FFT analyzer
│   └── tts.py         # Optional local Piper TTS with barge-in support
├── router/
│   └── parser.py      # Conversational Tier-0/1 local command router
├── hypr/
│   ├── ipc.py         # Direct Hyprland socket/event IPC & live desktop cache
│   ├── apps.py        # .desktop application index & fuzzy resolver
│   └── actions.py     # Local Hyprland, app, URL, audio & brightness executor
├── vision/
│   ├── capture.py     # Native-scale grim screenshot & high-res cropper
│   ├── input.py       # Native Wayland virtual pointer, drag & wtype input
│   ├── a11y.py        # AT-SPI client
│   ├── atspi_worker.py# Menu-prioritized AT-SPI tree walker
│   └── browser.py     # Zen Browser tab & history inspector
├── brain/
│   └── codex_pool.py  # Warm Codex app-server pool with round-robin & failover
└── hud/
    ├── server.py      # Unix socket broadcaster (independent state & audio streams)
    └── Hud.qml        # Native Quickshell Dynamic Island overlay
```

---

## Testing

```bash
source .venv/bin/activate
pytest -q --ignore=tests/test_agentic_e2e.py -k "not test_live_terra"
```

---

## Safety & Privacy

- **100% On-Device Audio:** Microphone audio is processed locally by Silero VAD and `parakeet:v3`; raw audio never leaves your machine.
- **Destructive Command Gate:** Shell actions matching `sudo`, `rm -rf`, `mkfs`, `dd if=`, `kill -9`, `git push --force`, `git reset --hard`, or `shutdown`/`reboot` pause for explicit voice or HUD confirmation with an atomic, expiring `confirm_id`.
- **Sandboxed Planner:** The Codex planner runs in a read-only sandbox with all built-in tools and MCP servers disabled; it only emits structured JSON action arrays validated and executed by the local daemon.
- **Session Logs:** Structured execution traces are stored locally in `~/.local/share/skydive/sessions/YYYY-MM-DD.jsonl`.

---

## Brand & Marketing Kit

Ready-to-use visual brand assets live in [`assets/`](assets/):

| Asset | Dimensions | Use |
|---|---|---|
| [`assets/skydive-mark.svg`](assets/skydive-mark.svg) / [`.png`](assets/skydive-mark.png) | `512 × 512` | App icon, avatar, favicon |
| [`assets/skydive-logo-dark.svg`](assets/skydive-logo-dark.svg) | `960 × 220` | Dark horizontal wordmark lockup |
| [`assets/skydive-hero.png`](assets/skydive-hero.png) | `1280 × 640` | GitHub hero banner & release header |
| [`assets/skydive-how-it-works.png`](assets/skydive-how-it-works.png) | `1280 × 560` | Plain-English 4-step user flowchart |
| [`assets/skydive-social-card.png`](assets/skydive-social-card.png) | `1200 × 630` | X / Twitter, LinkedIn, GitHub Social Preview |

**Brand Palette:** Stratosphere Obsidian `#05070B` · Deep Slate `#0D1320` · Glacial Sky `#38BDF8` / `#BAE6FD` · Frost White `#F8FAFC` · Live Emerald `#34D399` · **Typography:** `Geist` + `Geist Mono`.
