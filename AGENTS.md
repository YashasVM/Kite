# Kite Agent Rules & Architecture Notes

## Core User Preferences (Strict)

1. **Single Zen Browser Window Rule:**
   - **ALWAYS keep all browsing in ONE single Zen Browser window.**
   - NEVER spawn a second/separate Zen window (`--new-window`, `--blank-window`, Little Zen, or launching a duplicate Zen instance on another workspace) **unless the user explicitly asks for a "new window" or "separate window"**.
   - Opening URLs, sites (YouTube, GitHub, Twitter, etc.), and searches MUST reuse the existing Zen window with `--new-tab` (focusing its workspace/window if needed).

2. **Speed & Responsiveness First:**
   - Keep routine desktop actions on the ~2 ms local fast lane (`kite/router/parser.py`, `kite/router/context.py`, `kite/hypr/actions.py`).
   - Only attach full screenshots on Tier-2 turns that genuinely need vision; prefer text + keyboard shortcuts + AT-SPI semantic elements.

3. **Concurrent Multi-Tasking (Sub-Agents):**
   - Long-running installs, downloads, builds, updates, or background research MUST run via `["bg", title, cmd, app_hint]` or `["spawn", title, goal]` (`kite/brain/subagents.py`) so the Dynamic Island shows a Live-Activity progress plugin pill while the main agent stays free for concurrent commands.
   - Destructive / privileged commands (`sudo`, `pkexec`, `rm -rf`, etc.) ALWAYS go through the atomic confirmation card before running.
   - When an install completes, rescan `.desktop` apps automatically and report back to the main agent with a direct follow-up (e.g., `"OBS is installed. Want me to open it?"`).
