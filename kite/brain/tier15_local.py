"""Tier 1.5 local Qwen3-1.7B computer-use router backed by a warm llama-server.

Design goals:
  - Strictly computer-use actions ONLY (never answers general questions or summarizes
    the screen; those bypass via `is_tier15_eligible()` in <0.2ms or return `["defer","luna"]`).
  - Fits comfortably inside ~1.4 GiB VRAM on RTX 4050 alongside Superwhisper.
  - Grammar-constrained JSON decoding + KV prefix caching -> ~100-220 ms latency
    (6x-12x faster than cloud Luna/Terra).
  - Fail-safe: any timeout, invalid JSON, unknown app/window, or server outage
    returns None and falls cleanly through to Luna.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kite.brain.tier15_schema import (
    GBNF_GRAMMAR,
    SYSTEM_PROMPT,
    compile_tier15_to_local,
    format_user_input,
    is_tier15_eligible,
    validate_tier15_action,
)
from kite.hypr.apps import AppIndex
from kite.protocol import DesktopSnapshot, LocalAction

log = logging.getLogger("kite.tier15")

DEFAULT_MODEL_PATH = Path.home() / ".local" / "share" / "kite" / "models" / "kite-tier15-qwen3-1.7b-q4_k_m.gguf"
DEFAULT_LLAMA_BIN = Path.home() / ".local" / "bin" / "llama-server"


@dataclass
class Tier15Result:
    action: LocalAction | None
    raw_action: list[Any] | None
    latency_ms: float
    deferred: bool
    reason: str = ""


class LocalTier15Router:
    """Warm local llama-server client for Kite Tier-1.5 semantic computer-use routing."""

    def __init__(
        self,
        *,
        model_path: str | Path | None = None,
        llama_bin: str | Path | None = None,
        port: int = 18792,
        timeout_s: float = 1.5,
        enabled: bool | None = None,
    ):
        env_model = os.environ.get("KITE_TIER15_MODEL")
        self.model_path = Path(model_path or env_model or DEFAULT_MODEL_PATH).expanduser()
        self.llama_bin = Path(llama_bin or os.environ.get("KITE_LLAMA_SERVER") or DEFAULT_LLAMA_BIN).expanduser()
        if not self.llama_bin.is_file():
            found = shutil.which("llama-server")
            if found:
                self.llama_bin = Path(found)
        self.port = int(os.environ.get("KITE_TIER15_PORT", port))
        self.timeout_s = timeout_s
        if enabled is None:
            env_flag = os.environ.get("KITE_TIER15", "0").strip().lower()
            self.enabled = env_flag in ("1", "true", "on", "yes")
        else:
            self.enabled = enabled
        self._proc: subprocess.Popen | None = None
        self._ready = False
        self._lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        return self.enabled and self.model_path.is_file() and self.llama_bin.is_file()

    def _pick_device(self) -> list[str]:
        """Prefer discrete NVIDIA Vulkan device over integrated Intel graphics."""
        if env_dev := os.environ.get("KITE_TIER15_DEVICE"):
            return ["--device", env_dev]
        try:
            out = subprocess.check_output([str(self.llama_bin), "--list-devices"], text=True, timeout=5)
            for line in out.splitlines():
                if "NVIDIA" in line.upper() and ":" in line:
                    dev = line.strip().split(":", 1)[0].strip()
                    if dev:
                        return ["--device", dev]
        except Exception:
            pass
        return []

    async def start(self) -> bool:
        """Start the warm local llama-server if the fine-tuned GGUF model is installed."""
        if not self.available:
            return False
        async with self._lock:
            if self._ready and self._proc and self._proc.poll() is None:
                return True
            dev_args = await asyncio.to_thread(self._pick_device)
            try:
                self._proc = subprocess.Popen(
                    [
                        str(self.llama_bin),
                        "-m", str(self.model_path),
                        *dev_args,
                        "--host", "127.0.0.1",
                        "--port", str(self.port),
                        "-ngl", "99",
                        "-c", "2048",
                        "-np", "1",
                        "--no-webui",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                log.warning("Tier-1.5 llama-server failed to launch: %s", exc)
                return False

            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    log.warning("Tier-1.5 llama-server exited during startup (rc=%s)", self._proc.returncode)
                    self._proc = None
                    return False
                if await asyncio.to_thread(self._health_ok):
                    self._ready = True
                    # Prime KV cache with the static system prompt once.
                    await asyncio.to_thread(self._prime_cache)
                    log.info("Tier-1.5 local router ready on 127.0.0.1:%d (%s)", self.port, self.model_path.name)
                    return True
                await asyncio.sleep(0.2)
            await self.stop()
            return False

    async def stop(self) -> None:
        self._ready = False
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 3)
            except Exception:
                proc.kill()

    def _health_ok(self) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=0.5) as r:
                return r.status == 200
        except Exception:
            return False

    def _prime_cache(self) -> None:
        try:
            self._complete_sync('{"req":"warmup","ws":1,"act":null,"wins":[]}', n_predict=4)
        except Exception:
            pass

    def _complete_sync(self, user_json: str, *, n_predict: int = 48) -> str:
        prompt = (
            f"<|im_start|>system\n{SYSTEM_PROMPT}<|im_end|>\n"
            f"<|im_start|>user\n{user_json}<|im_end|>\n"
            f"<|im_start|>assistant\n<think>\n\n</think>\n"
        )
        body = json.dumps({
            "prompt": prompt,
            "n_predict": n_predict,
            "temperature": 0.0,
            "top_k": 1,
            "grammar": GBNF_GRAMMAR,
            "cache_prompt": True,
            "stop": ["<|im_end|>", "\n"],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/completion",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return (data.get("content") or "").strip()

    async def route(
        self,
        transcript: str,
        snapshot: DesktopSnapshot,
        app_index: AppIndex | None = None,
    ) -> Tier15Result:
        """Attempt fast local computer-use routing. Returns deferred=True to fall back to Luna."""
        t0 = time.perf_counter()
        if not self._ready:
            return Tier15Result(None, None, 0.0, True, "not_ready")
        if not is_tier15_eligible(transcript):
            return Tier15Result(None, None, (time.perf_counter() - t0) * 1000.0, True, "ineligible")

        # Build opaque window table so the model never sees/hallucinates raw hex addresses.
        windows: list[dict[str, Any]] = []
        window_map: dict[str, dict[str, Any]] = {}
        active_win_id: str | None = None
        for idx, w in enumerate(snapshot.windows[:12], start=1):
            wid = f"w{idx}"
            if w.address == snapshot.active_window:
                active_win_id = wid
            entry = {
                "id": wid,
                "ws": getattr(w, "workspace_id", getattr(w, "workspace", 1)),
                "app": getattr(w, "app_class", getattr(w, "wm_class", "")),
                "title": w.title,
                "address": w.address,
            }
            windows.append(entry)
            window_map[wid] = entry

        installed_apps: list[str] = []
        if app_index is not None and getattr(app_index, "entries", None):
            installed_apps = sorted({a.name for a in app_index.entries.values()})[:20]

        user_json = format_user_input(
            transcript,
            active_ws=snapshot.active_workspace,
            windows=windows,
            active_win_id=active_win_id,
            installed_apps=installed_apps,
        )

        try:
            raw = await asyncio.to_thread(self._complete_sync, user_json)
        except Exception as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            log.debug("Tier-1.5 request failed (%.0f ms): %s", ms, exc)
            return Tier15Result(None, None, ms, True, f"error:{type(exc).__name__}")

        ms = (time.perf_counter() - t0) * 1000.0
        try:
            parsed = json.loads(raw)
        except Exception:
            return Tier15Result(None, None, ms, True, "invalid_json")

        if not validate_tier15_action(parsed) or parsed == ["defer", "luna"]:
            return Tier15Result(None, parsed if isinstance(parsed, list) else None, ms, True, "defer")

        compiled = compile_tier15_to_local(
            parsed,
            transcript=transcript,
            window_map=window_map,
            app_index=app_index,
        )
        if compiled is None:
            return Tier15Result(None, parsed, ms, True, "compile_rejected")

        return Tier15Result(compiled, parsed, ms, False, "matched")
