"""Short-lived conversational state and durable, app-specific shortcuts."""

import json
import re
import shlex
import tomllib
from collections import OrderedDict, deque
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import urlsplit

from kite.protocol import LocalAction
from kite.router.parser import parse_number


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split()).strip(" .,!?").removeprefix("please ").removesuffix(" please")


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as temp:
        tmp = Path(temp.name)
        try:
            temp.write(text)
            temp.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


class UndoManager:
    def __init__(self, maxlen: int = 32):
        self._stack = deque(maxlen=maxlen)

    def push(self, kind: str, payload: dict):
        self._stack.append((kind, dict(payload)))

    def pop(self) -> tuple[str, dict] | None:
        return self._stack.pop() if self._stack else None

    def __len__(self):
        return len(self._stack)


class MacroStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else Path.home() / ".config/kite/macros.toml"
        self._mtime = None
        self._macros = {}

    def _load(self, *, writing=False):
        try:
            mtime = self.path.stat().st_mtime_ns
            if mtime == self._mtime:
                return
            data = tomllib.loads(self.path.read_text(encoding="utf-8")).get("macros", {})
            if not isinstance(data, dict):
                raise TypeError("Expected a macros table")
            self._macros = {_normalize(k): v.get("steps", v.get("actions"))
                            for k, v in data.items() if isinstance(v, dict)}
            self._mtime = mtime
        except FileNotFoundError:
            self._macros, self._mtime = {}, None
        except (ValueError, TypeError, OSError):
            if writing:
                raise
            self._macros, self._mtime = {}, None

    def match(self, clean_text: str) -> list | None:
        self._load()
        steps = self._macros.get(_normalize(clean_text))
        return deepcopy(steps) if isinstance(steps, list) and steps else None

    def save_macro(self, name: str, steps: list):
        self._load(writing=True)
        name = _normalize(name)
        if not name or not steps or not isinstance(steps, list):
            raise ValueError("Expected a macro name and steps")
        macros = {**self._macros, name: steps}
        lines = []
        for key, values in macros.items():
            if isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values):
                field_name = "steps"
            elif safe_recipe(values):
                field_name = "actions"
                # Optional workspace values are omitted in TOML, which has no null.
                values = [v[:-1] if v[-1] is None else v for v in values]
            else:
                raise ValueError("Expected spoken commands or safe actions")
            lines.append(f"[macros.{json.dumps(key, ensure_ascii=False)}]\n{field_name} = {json.dumps(values, ensure_ascii=False)}\n")
        _write(self.path, "\n".join(lines))
        self._mtime = None


def _safe_step(step: list) -> bool:
    match step:
        case ["k", str(key)]:
            return bool(re.fullmatch(
                r"ctrl\+(?:shift\+)?(?:[acflnrt0-9]|tab|equal|minus|home|end)|alt\+(?:left|right|tab)|"
                r"home|end|page_?(?:up|down)|f5|escape|left|right|up|down|space|tab", key, re.IGNORECASE))
        case ["s", int(n)]:
            return 0 < abs(n) <= 100
        case ["wait", int(n)]:
            return 0 < n <= 3000
        case ["h", str(dispatcher), *args]:
            return (dispatcher in {"workspace", "focuswindow", "movefocus", "fullscreen", "togglefloating",
                                   "movetoworkspace", "movetoworkspacesilent", "swapwindow", "togglesplit"}
                    and (not args or (len(args) == 1 and isinstance(args[0], str)
                                      and bool(re.fullmatch(r"[\w: .+-]*", args[0])))))
        case ["app" | "url" as kind, str(value), *ws]:
            if ws and (len(ws) != 1 or ws[0] is not None and not (type(ws[0]) is int and 1 <= ws[0] <= 150)):
                return False
            if kind == "app":
                return bool(re.fullmatch(r"[\w.][\w .-]*", value))
            parsed = urlsplit(value)
            return parsed.scheme in ("https", "http") and bool(parsed.hostname) and not re.search(r"[\s\x00-\x1f]", value)
        case ["sh", cmd]:
            # Allow only narrow utility invocations. Never replay a shell expression.
            argv = shlex.split(cmd) if isinstance(cmd, str) else cmd
            return (isinstance(argv, list) and all(isinstance(a, str) for a in argv)
                    and bool(re.fullmatch(
                        r"playerctl (?:play|pause|play-pause|next|previous|status)|brightnessctl (?:get|set \d{1,2}%[+-]?)|"
                        r"wpctl (?:get-volume @DEFAULT_AUDIO_SINK@|set-volume @DEFAULT_AUDIO_SINK@ \d{1,2}%[+-]?)|"
                        r"date|pwd|uptime|echo [\w .-]+", " ".join(argv))))
    return False


def safe_recipe(actions: list) -> bool:
    try:
        return (isinstance(actions, list) and bool(actions)
                and all(_safe_step(step) for step in actions)
                and any(step[0] != "wait" for step in actions))
    except ValueError:
        return False


_UNCACHEABLE_WORDS = frozenset(
    "faster slower more less higher lower up down stop pause resume again undo yes no ok okay "
    "and but or the a an it that this wait hold on enough".split()
)


def _cacheable_transcript(transcript: str) -> bool:
    norm = _normalize(transcript)
    words = norm.split()
    if not words or all(w in _UNCACHEABLE_WORDS for w in words):
        return False
    return True


class SkillCache:
    """Replay complete successful recipes only in the app where they were learned."""

    def __init__(self, path: Path | None = None, max_entries: int = 200):
        self.path = Path(path) if path else Path.home() / ".local/share/kite/skill_cache.json"
        self.max_entries = min(200, max(1, max_entries))
        self._entries = OrderedDict()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, actions in list(data.items())[-self.max_entries:]:
                    try:
                        parsed = json.loads(key)
                        phrase = parsed[0] if isinstance(parsed, list) and parsed else ""
                    except (ValueError, TypeError):
                        phrase = ""
                    if _cacheable_transcript(phrase) and safe_recipe(actions):
                        self._entries[key] = actions
        except (OSError, ValueError):
            pass

    @staticmethod
    def _key(transcript: str, active_app: str):
        return json.dumps([_normalize(transcript), active_app.casefold().strip()])

    def lookup(self, transcript: str, active_app: str) -> list | None:
        if not _cacheable_transcript(transcript):
            return None
        key = self._key(transcript, active_app)
        if key in self._entries:
            self._entries.move_to_end(key)
            return deepcopy(self._entries[key])
        return None

    def record(self, transcript: str, active_app: str, actions: list) -> bool:
        if not _cacheable_transcript(transcript) or not safe_recipe(actions):
            return False
        # Do not cache pure scroll bursts (they hijack cruise scrolling).
        if all(step[0] == "s" for step in actions):
            return False
        key = self._key(transcript, active_app)
        self._entries[key] = deepcopy(actions)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        try:
            _write(self.path, json.dumps(self._entries))
        except OSError:
            return False
        return True


@dataclass
class ConversationContext:
    last_domain: str = ""
    last_action: LocalAction | None = None
    last_at: float = 0.0
    previous_workspace: int | None = None
    active_app: str = ""
    cruise_active: bool = False
    macros: MacroStore = field(default_factory=MacroStore)
    skill_cache: SkillCache = field(default_factory=SkillCache)

    def remember(self, action: LocalAction, *, now: float | None = None):
        if action.action.startswith("kite."):
            return
        if action.action == "cruise.scroll":
            self.cruise_active = True
        elif action.action == "cruise.stop":
            self.cruise_active = False
        domain = action.action.partition(".")[0]
        if action.action == "batch":
            domain = action.args["steps"][-1].action.partition(".")[0]
        if domain == "workspace" and self.last_action and self.last_action.action == "workspace.switch":
            self.previous_workspace = self.last_action.args["workspace"]
        self.last_domain = {"audio": "volume", "cruise": "scroll", "browser": "tab", "web": "tab"}.get(domain, domain)
        self.last_action = action
        self.last_at = monotonic() if now is None else now

    def resolve_followup(self, clean_text: str, *, now: float | None = None) -> LocalAction | None:
        text = _normalize(clean_text)
        # While cruise-control scrolling is active, steering/stopping takes absolute priority!
        if self.cruise_active:
            if (
                text in {"stop", "stop it", "pause", "pause pause", "hold on", "enough", "that's enough", "wait", "halt", "stop scroll", "stop scrolling", "pause scrolling"}
                or re.search(r"\b(?:stop|pause|end|quit|halt)\b.*\bscroll", text)
            ):
                return LocalAction(0, "cruise.stop", {}, text)
            if text in {"faster", "a bit faster", "much faster", "speed up", "more", "scroll faster", "keep scrolling faster", "keep scrolling down faster", "keep scrolling up faster", "go faster"}:
                return LocalAction(0, "cruise.speed", {"delta": 1}, text)
            if text in {"slower", "a bit slower", "slow down", "less", "scroll slower", "keep scrolling slower", "go slower"}:
                return LocalAction(0, "cruise.speed", {"delta": -1}, text)
            if text in {"reverse", "other way", "flip", "scroll up", "up"}:
                return LocalAction(0, "cruise.scroll", {"direction": "up"}, text)
            if text in {"scroll down", "down"}:
                return LocalAction(0, "cruise.scroll", {"direction": "down"}, text)
        if steps := self.macros.match(text):
            if all(isinstance(s, str) for s in steps):
                return LocalAction(0, "macro", {"steps": steps}, text)
            if safe_recipe(steps):
                return LocalAction(0, "skill.replay", {"actions": steps}, text)
        age = (monotonic() if now is None else now) - self.last_at
        if text in ("again", "do that again", "one more time"):
            if self.last_action and 0 <= age <= 60:
                return replace(self.last_action, raw_transcript=text)
            return None
        if 0 <= age <= 20 and (action := self._relative(text)):
            return action
        if actions := self.skill_cache.lookup(text, self.active_app):
            return LocalAction(0, "skill.replay", {"actions": actions}, text)
        return None

    def _relative(self, text: str) -> LocalAction | None:
        domain = self.last_domain
        if text == "the other one":
            if domain == "workspace":
                if self.previous_workspace:
                    return LocalAction(0, "workspace.switch", {"workspace": self.previous_workspace}, text)
                return LocalAction(0, "workspace.prev", {}, text)
            if domain == "tab":
                return LocalAction(0, "tab.prev", {}, text)
            if domain in ("window", "app"):
                return LocalAction(0, "window.other", {}, text)
        n = parse_number(re.sub(r" ?(?:%|percent)$", "", text), workspace=domain == "workspace")
        positive = text in ("higher", "more", "a bit more", "up", "louder")
        negative = text in ("lower", "less", "a bit less", "down", "quieter", "softer")
        if text in ("louder", "quieter", "softer"):
            domain = "volume"
        if domain in ("volume", "brightness"):
            verb = "audio.adjust" if domain == "volume" else "brightness.adjust"
            if n is not None and (domain == "volume" or n <= 100):
                return LocalAction(0, verb, {"percent": n}, text)
            if positive or negative:
                return LocalAction(0, verb, {"delta": 5 if positive else -5}, text)
        if domain == "tab":
            if n and n <= 9:
                return LocalAction(0, "tab.select", {"number": n}, text)
            if positive or negative:
                return LocalAction(0, "tab.next" if positive else "tab.prev", {}, text)
        if domain == "workspace":
            if (positive or negative) and self.last_action and "workspace" in self.last_action.args:
                n = self.last_action.args["workspace"] + (1 if positive else -1)
            if n and 1 <= n <= 150:
                return LocalAction(0, "workspace.switch", {"workspace": n}, text)
        if domain == "scroll" and (positive or negative):
            dy = self.last_action.args.get("dy", 3) if self.last_action else 3
            if text in ("up", "down"):
                dy = -3 if text == "up" else 3
            elif negative:
                dy = -dy
            return LocalAction(0, "scroll.step", {"dy": dy}, text)
        return None
