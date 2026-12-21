"""Ultra-fast control CLI for Skydive Linux (`skydive-ctl`)."""

from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path


def _sock_path() -> Path:
    base = Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/skydive-{os.getuid()}"))
    return base / "skydive" / "ctl.sock"


def send_ctl(payload: dict, timeout: float = 35.0) -> dict:
    sock_path = _sock_path()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            data = s.recv(4096)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
    raw = b"".join(chunks).decode("utf-8").strip()
    return json.loads(raw) if raw else {"ok": False, "error": "empty reply"}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(
            "usage: skydive-ctl <down|up|toggle|cancel|handsfree [on|off]|tts on|off|mute [on|off]|status|stop|text [--astra] TEXT>"
        )
        return 0

    cmd = args[0].lower()
    payload: dict
    if cmd in ("down", "up", "toggle", "cancel", "status", "stop"):
        payload = {"cmd": cmd}
    elif cmd in ("handsfree", "mute", "tts"):
        if cmd == "tts" and (len(args) != 2 or args[1].lower() not in ("on", "off")):
            print("usage: skydive-ctl tts on|off", file=sys.stderr)
            return 2
        payload = {"cmd": cmd}
        if len(args) > 1:
            payload["enabled"] = args[1].lower() in ("1", "true", "on", "yes")
    elif cmd == "text":
        rest = args[1:]
        use_astra = False
        if rest and rest[0] == "--astra":
            use_astra = True
            rest = rest[1:]
        text = " ".join(rest).strip()
        if not text:
            print("error: text required", file=sys.stderr)
            return 2
        payload = {"cmd": "text", "text": text, "astra": use_astra}
    else:
        # Treat bare text as a direct command for speed!
        payload = {"cmd": "text", "text": " ".join(args)}

    try:
        resp = send_ctl(payload)
    except OSError as exc:
        print(f"error: Skydive daemon not running ({exc})", file=sys.stderr)
        return 1

    if cmd == "text" or payload.get("cmd") == "text":
        tier = resp.get("tier", "?")
        ms = resp.get("latency_ms", 0)
        summary = resp.get("summary", resp.get("error", ""))
        print(f"[{tier} | {ms:.1f}ms] {summary}")
    else:
        print(json.dumps(resp))
    return 0 if resp.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
