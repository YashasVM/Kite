"""Full-utterance local commands. Leave compound requests to the planner."""

import re

from skydive.hypr.apps import AppIndex, ZEN_ALIASES
from skydive.protocol import EscalateAction, LocalAction, RouteResult

_NUMBERS = dict(enumerate("zero one two three four five six seven eight nine ten".split()))
_VALUES = {name: n for n, name in _NUMBERS.items()}
_NUMBER = r"(?:[0-9]{1,3}|" + "|".join(_VALUES) + ")"
_WS_VALUES = {**_VALUES, "to": 2, "too": 2, "for": 4}
_ZEN = "(?:" + "|".join(map(re.escape, ZEN_ALIASES)) + ")"
_URL = r"(?:https?://)?(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?(?:[/?#]\S*)?"
_WAKE = r"(?:skydive|skydave|skydrive|skydev|kydive|scydive|sky\s*dive|sky\s*drive|sky)"
_WS = rf"(?:work\s*space|desktop)\s*(?:number\s*|#\s*)?({_NUMBER}|too|to|for)"
_VISION = re.compile(r"\b(?:click|press|scroll|read|type|typing|drag|hover|pointer|cursor|on (?:the |my |your )?screen|screen contents|look at)\b")
_COMPOUND = re.compile(r"\b(?:then|and|afterwards|before|after)\b|[;\n]")
_SIMPLE = {
    "skydive.stop": r"stop|cancel|abort|never ?mind",
    "skydive.stop_listening": rf"(?:stop|pause) listening|mute (?:{_WAKE}|mic|microphone)|go to sleep",
    "skydive.quit": rf"(?:close|quit|exit|shut ?down|kill) (?:{_WAKE}|yourself)|turn off {_WAKE}",
    "window.close": r"close(?: (?:the (?:current |active )?|this |current |active )?(?:window|app))?|close it",
    "window.fullscreen": r"(?:toggle |go |make (?:it |this window )?)?full ?screen(?: (?:the )?window)?",
    "window.float": r"(?:toggle )?float(?:ing)?(?: (?:the |this )?window| mode)?",
    "media.play_pause": r"(?:toggle )?(?:play[ /]pause|play|pause|resume)(?: (?:the )?(?:music|media|song|video))?",
    "media.next": r"(?:next|skip)(?: (?:track|song))?",
    "media.prev": r"(?:previous|prev|last)(?: (?:track|song))?",
    "keyboard.copy": r"copy(?: (?:this|it|that|selection))?",
    "keyboard.paste": r"paste(?: (?:this|it|that|here))?",
}


def _number(word: str, values=_VALUES) -> int:
    return int(word) if word.isdigit() else values[word]


class CommandRouter:
    def __init__(self, app_index: AppIndex):
        self.apps = app_index

    def route(self, transcript: str) -> RouteResult:
        clean = " ".join(transcript.split()).strip(" .,!?")
        clean = re.sub(
            rf"^(?:(?:(?:hey|okay|ok|yo)(?: {_WAKE})?|{_WAKE}|please|just|uh|um|(?:can|could|would) (?:you|i|we))[, .!?]+)+",
            "",
            clean,
            flags=re.I,
        )
        clean = re.sub(r"\b(?:uh|um)\b\s*", "", clean, flags=re.I)
        clean = re.sub(r"[, ]+please$", "", clean, flags=re.I)
        text = clean.casefold()

        def local(action, tier=0, **args):
            return LocalAction(tier, action, args, transcript)

        def escalate(reason="unknown_intent"):
            return EscalateAction(transcript=transcript, reason=reason, needs_vision=bool(_VISION.search(text)))

        if m := re.fullmatch(rf"(?:move|send)(?: (?:the (?:current |active )?|this |current |active )?(?:window|app|it|this))? (?:to )?{_WS}(?: (?:and )?(follow(?: it| me)?|switch(?: to it)?))?", text):
            if n := _number(m[1], _WS_VALUES):
                return local("window.move", workspace=n, follow=bool(m[2]))
        # Only consume a single explicit Zen navigation or search.
        browser = re.fullmatch(
            rf"(?:open|launch|start) (?:the )?{_ZEN}(?: (?:on |in )?{_WS})?,? "
            r"and (?:then )?(search(?: for)?|go to|open|visit) (.+)", clean, re.I,
        )
        site = re.fullmatch(
            rf"open (.+) (?:on|in|with) (?:the )?{_ZEN}(?: (?:on |in )?{_WS})?", clean, re.I,
        )
        if browser or site:
            if browser:
                workspace, verb, destination = browser.groups()
            else:
                destination, workspace = site.groups()
                verb = "open"
            if _COMPOUND.search(destination.casefold()):
                return escalate("compound_command")
            args = {"browser": "zen"}
            if workspace:
                args["workspace"] = _number(workspace.casefold(), _WS_VALUES)
                if not args["workspace"]:
                    return escalate("invalid_workspace")
            if verb.casefold().startswith("search"):
                return local("web.search", 0, query=destination, **args)
            if destination.casefold() == "twitter":
                destination = "https://twitter.com"
            if re.fullmatch(_URL, destination, re.I):
                url = destination if "://" in destination else "https://" + destination
                return local("web.open", 0, url=url, **args)
            return escalate("unknown_site")
        if re.search(r"\b(?:and then|then|and (?:open|close|click|type|press|switch|move|search|play|scroll|paste|read))\b", text):
            return escalate("compound_command")
        if m := re.fullmatch(r"(?:search(?: (?:the web|online|google))?(?: for)?|google|look up) (.+)", clean, re.I):
            return local("web.search", 1, query=m[1])
        if m := re.fullmatch(rf"(?:open|visit|go to|browse to) ({_URL})", clean, re.I):
            url = m[1]
            return local("web.open", 1, url=url if "://" in url else "https://" + url)

        if _COMPOUND.search(text):
            return escalate("compound_command")
        if m := re.fullmatch(rf"(?:(?:switch(?: back)?|go(?: back)?|jump|change|focus|open(?: up)?)(?: to)? )?{_WS}", text):
            if n := _number(m[1], _WS_VALUES):
                return local("workspace.switch", workspace=n)
        for action, pattern in _SIMPLE.items():
            if re.fullmatch(pattern, text):
                return local(action)
        if m := re.fullmatch(r"(mute|unmute|toggle mute)(?: (?:the )?(?:audio|sound|volume))?", text):
            return local("audio.mute", state={"mute": "1", "unmute": "0", "toggle mute": "toggle"}[m[1]])
        if m := re.fullmatch(rf"(?:(increase|raise|decrease|lower|turn up|turn down|turn|set) )?(?:the )?(?:screen )?(volume|sound|brightness)(?: (up|down|to))?(?: (?:by )?({_NUMBER})(?: ?%| percent)?)?", text):
            verb, kind, direction, amount = m.groups()
            action = "brightness.adjust" if kind == "brightness" else "audio.adjust"
            value = _number(amount) if amount else 5
            if value <= 100:
                if direction == "to" or verb == "set" or (not verb and not direction):
                    if amount:
                        return local(action, percent=value)
                elif direction or verb not in (None, "turn"):
                    down = direction == "down" or verb in ("lower", "decrease", "turn down")
                    return local(action, delta=-value if down else value)
        if m := re.fullmatch(r"(open up|open|launch|start|run|focus(?: on)?|switch to|go to|bring up) (?:it )?(?:the )?(.+)", text):
            verb, query = m.groups()
            args = {}
            if ws := re.search(rf" (?:(?:on|in|at|to) )?{_WS}$", query):
                args["workspace"] = _number(ws[1], _WS_VALUES)
                if not args["workspace"]:
                    return escalate("invalid_workspace")
                query = query[:ws.start()]
            elif here := re.search(r" (?:here|on this workspace|in this workspace)$", query):
                args["current_workspace"] = True
                query = query[:here.start()]
            if app := self.apps.resolve(query):
                action = "app.focus" if verb.startswith(("focus", "switch", "go")) else "app.open"
                return local(action, 1, app=app.desktop_id, **args)
            return escalate("unknown_app")
        return escalate()
