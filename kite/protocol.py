"""Shared typed protocol & contracts between Kite subsystems."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
import os


def runtime_dir() -> Path:
    base = Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/kite-{os.getuid()}"))
    d = base / "kite"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d


VOICE_SOCK = lambda: runtime_dir() / "voice.sock"
CTL_SOCK = lambda: runtime_dir() / "ctl.sock"
HUD_SOCK = lambda: runtime_dir() / "hud.sock"
PID_FILE = lambda: runtime_dir() / "daemon.pid"


@dataclass(frozen=True, slots=True)
class WindowInfo:
    address: str
    app_class: str
    title: str
    workspace_id: int
    x: int
    y: int
    width: int
    height: int
    floating: bool = False
    fullscreen: bool = False
    pid: int = 0


@dataclass(frozen=True, slots=True)
class MonitorInfo:
    id: int
    name: str
    x: int
    y: int
    phys_width: int
    phys_height: int
    scale: float
    focused: bool = False
    active_workspace: int = 1

    @property
    def logical_width(self) -> float:
        return self.phys_width / (self.scale or 1.0)

    @property
    def logical_height(self) -> float:
        return self.phys_height / (self.scale or 1.0)


@dataclass(frozen=True, slots=True)
class DesktopSnapshot:
    active_workspace: int
    active_window: str | None
    monitors: tuple[MonitorInfo, ...]
    windows: tuple[WindowInfo, ...]

    def compact_text(self, max_windows: int = 16) -> str:
        """~80-140 token desktop summary with spatial tags for fast LLM & router understanding."""
        mon = next((m for m in self.monitors if m.focused), self.monitors[0] if self.monitors else None)
        mon_w = mon.logical_width if mon else 1536.0
        mon_h = mon.logical_height if mon else 864.0
        mon_x = mon.x if mon else 0.0
        mon_y = mon.y if mon else 0.0
        mon_str = f"{int(round(mon_w))}x{int(round(mon_h))}"
        lines = [f"ws={self.active_workspace} focus={self.active_window or 'none'} monitor={mon_str}"]
        for w in self.windows[:max_windows]:
            mark = "*" if w.address == self.active_window else " "
            title = w.title.replace("\n", " ")[:60]
            cx = (w.x + w.width / 2 - mon_x) / max(mon_w, 1.0)
            cy = (w.y + w.height / 2 - mon_y) / max(mon_h, 1.0)
            tags: list[str] = []
            if w.fullscreen or (w.width >= mon_w * 0.92 and w.height >= mon_h * 0.85):
                tags.append("full")
            else:
                if cx < 0.38:
                    tags.append("left")
                elif cx > 0.62:
                    tags.append("right")
                if cy < 0.35:
                    tags.append("top")
                elif cy > 0.65:
                    tags.append("bottom")
            if w.floating:
                tags.append("float")
            tag_str = f" [{' '.join(tags)}]" if tags else ""
            lines.append(
                f'{mark}ws{w.workspace_id} {w.address} {w.app_class} "{title}" {w.x},{w.y},{w.width},{w.height}{tag_str}'
            )
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class LocalAction:
    tier: Literal[0, 1]
    action: str
    args: dict[str, Any] = field(default_factory=dict)
    raw_transcript: str = ""


@dataclass(frozen=True, slots=True)
class EscalateAction:
    tier: Literal[2] = 2
    transcript: str = ""
    reason: str = "unknown_intent"
    needs_vision: bool = False


RouteResult = LocalAction | EscalateAction


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    ok: bool
    summary: str
    tier: str  # "local" | "luna" | "astra" | "error"
    latency_ms: float
    transcript: str = ""
    detail: str = ""


@dataclass(frozen=True, slots=True)
class HudEvent:
    state: Literal["idle", "listening", "thinking", "acting", "done", "error"]
    transcript: str = ""
    summary: str = ""
    tier: str = ""
    latency_ms: float = 0.0
    level: float = 0.0  # 0.0..1.0 mic RMS level while listening
    handsfree: bool = False
    bands: tuple[float, ...] = ()  # 9-band FFT voice spectrum (0.0..1.0)
    progress: float = -1.0  # -1.0 indeterminate, 0.0..1.0 determinate progress
    step: int = 0
    max_steps: int = 0
    command: str = ""
    kind: str = ""  # "", "command", "action", "vision", "thinking", "confirm", "cruise"
    type: str = "state"
    revision: int = 0
    capture_id: int = 0
    confirm_id: str = ""
    accent: str = ""  # "", "local", "brain", "vision", "cruise", "error"
    badge: str = ""  # e.g. "2ms ⚡", "Scroll ↓ 1×"
    undoable: bool = False
    chips: tuple[str, ...] = ()

    def to_json_line(self) -> str:
        import json

        return json.dumps(asdict(self), separators=(",", ":")) + "\n"


@dataclass(frozen=True, slots=True)
class HudAudioEvent:
    capture_id: int = 0
    level: float = 0.0
    bands: tuple[float, ...] = ()
    type: str = "audio"

    def to_json_line(self) -> str:
        import json

        return json.dumps(asdict(self), separators=(",", ":")) + "\n"


@dataclass(frozen=True, slots=True)
class OverlayCue:
    """Visual Ghost Cursor / target ripple / window highlight event for Quickshell overlay."""

    kind: Literal["click", "double_click", "right_click", "drag", "highlight", "crop", "scroll"]
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    x2: float = 0.0
    y2: float = 0.0
    label: str = ""
    duration_ms: int = 340
    type: str = "cue"

    def to_json_line(self) -> str:
        import json

        return json.dumps(asdict(self), separators=(",", ":")) + "\n"


@dataclass(frozen=True, slots=True)
class BackgroundJobSnapshot:
    """Live state of a concurrent background sub-agent or long-running command."""

    id: str
    title: str
    kind: Literal["shell", "agent", "install"] = "shell"
    status: Literal["running", "done", "error", "cancelled"] = "running"
    detail: str = ""
    progress: float = -1.0  # -1.0 indeterminate, 0.0..1.0 determinate
    started_at: float = 0.0
    elapsed_s: float = 0.0
    app_hint: str = ""
    output_tail: str = ""
    command: str = ""

    def to_hud_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "kind": self.kind,
            "status": self.status,
            "detail": self.detail,
            "progress": round(self.progress, 3) if self.progress >= 0 else -1.0,
            "elapsed_s": round(self.elapsed_s, 1),
            "app_hint": self.app_hint,
        }


@dataclass(frozen=True, slots=True)
class HudJobsEvent:
    """Independent stream of active/recently-finished background sub-agent plugin pills."""

    jobs: tuple[dict[str, Any], ...] = ()
    type: str = "jobs"

    def to_json_line(self) -> str:
        import json

        return json.dumps(asdict(self), separators=(",", ":")) + "\n"
