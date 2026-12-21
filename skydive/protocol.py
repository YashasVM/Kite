"""Shared typed protocol & contracts between Skydive subsystems."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal
import os


def runtime_dir() -> Path:
    base = Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/skydive-{os.getuid()}"))
    d = base / "skydive"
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
        """~80-120 token desktop summary for text-first LLM prompts."""
        mon = next((m for m in self.monitors if m.focused), self.monitors[0] if self.monitors else None)
        mon_str = f"{int(round(mon.logical_width))}x{int(round(mon.logical_height))}" if mon else "1536x864"
        lines = [f"ws={self.active_workspace} focus={self.active_window or 'none'} monitor={mon_str}"]
        for w in self.windows[:max_windows]:
            mark = "*" if w.address == self.active_window else " "
            title = w.title.replace("\n", " ")[:48]
            lines.append(
                f'{mark}ws{w.workspace_id} {w.address} {w.app_class} "{title}" {w.x},{w.y},{w.width},{w.height}'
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
    kind: str = ""  # "", "command", "action", "vision", "thinking", "confirm"
    type: str = "state"
    revision: int = 0
    capture_id: int = 0
    confirm_id: str = ""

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
