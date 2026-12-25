"""Full-utterance, deterministic routing for desktop commands."""

import re
from typing import Any
from urllib.parse import quote_plus

from kite.hypr.apps import ZEN_ALIASES, AppIndex
from kite.protocol import EscalateAction, LocalAction, RouteResult

SITE_URLS = {
    "youtube": "https://www.youtube.com", "youtube music": "https://music.youtube.com",
    "github": "https://github.com", "reddit": "https://www.reddit.com",
    "twitter": "https://twitter.com", "x": "https://x.com", "gmail": "https://mail.google.com",
    "calendar": "https://calendar.google.com", "chatgpt": "https://chatgpt.com",
    "claude": "https://claude.ai", "netflix": "https://www.netflix.com",
    "spotify": "https://open.spotify.com", "twitch": "https://www.twitch.tv",
    "linkedin": "https://www.linkedin.com", "notion": "https://www.notion.so",
    "linear": "https://linear.app", "discord": "https://discord.com/app",
    "whatsapp": "https://web.whatsapp.com", "wikipedia": "https://www.wikipedia.org",
    "amazon": "https://www.amazon.com", "google maps": "https://maps.google.com",
    "google drive": "https://drive.google.com", "google docs": "https://docs.google.com",
    "figma": "https://www.figma.com", "hacker news": "https://news.ycombinator.com",
}
_SEARCH = {"youtube": "/results?search_query=", "youtube music": "/search?q=", "github": "/search?q="}

_UNITS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_VALUES = {word: i for i, word in enumerate(_UNITS)}
_TENS = ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_VALUES.update({word: i * 10 for i, word in enumerate(_TENS, 2)})
_VALUES.update(max=100, full=100, half=50)
_WS_VALUES = {"to": 2, "too": 2, "for": 4}
_SMALL = rf"(?:(?:{'|'.join(_TENS)})(?:[ -](?:{'|'.join(_UNITS[1:10])}))?|{'|'.join(_UNITS)})"
_NUMBER = rf"(?:[0-9]{{1,3}}|max|half|full|(?:(?:one |a )?hundred(?: (?:and )?{_SMALL})?)|{_SMALL})"
_ZEN = "(?:" + "|".join(map(re.escape, ZEN_ALIASES)) + ")"
_URL = r"(?:https?://)?(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?(?:[/?#]\S*)?"
_WAKE = r"(?:kite|kyte|kight|kide|kytes|kites|skydive|sky\s*dive)"
_WS = rf"(?:work\s*space|desktop)\s*(?:number\s*|#\s*)?({_NUMBER}|too|to|for)"
_VISION = re.compile(r"\b(?:click|press|scroll|read|type|typing|drag|hover|pointer|cursor|on (?:the |my |your )?screen|screen contents|look at)\b")
_COMPOUND = re.compile(r"\b(?:then|and|afterwards|before|after)\b|[;\n]")
_SIMPLE_PATTERNS = {
    "kite.stop": r"stop|cancel|abort|never ?mind",
    "kite.stop_listening": rf"(?:stop|pause) listening|mute (?:{_WAKE}|mic|microphone)|go to sleep",
    "kite.quit": rf"(?:close|quit|exit|shut ?down|kill) (?:{_WAKE}|yourself)|turn off {_WAKE}",
    "jobs.list": r"what(?:['’]?s| is) running|(?:show )?(?:background|running|active) (?:tasks|jobs)",
    "jobs.cancel_all": r"(?:cancel|stop) all (?:background (?:tasks|jobs)|jobs)",
    "window.close": r"close(?: (?:the (?:current |active )?|this |current |active )?(?:window|app))?|close it",
    "window.fullscreen": r"(?:toggle |go |make (?:it |this window )?(?:to )?)?full ?screen(?: (?:the )?window)?",
    "window.float": r"(?:toggle )?float(?:ing)?(?: (?:the |this )?window| mode)?",
    "media.play_pause": r"(?:toggle )?(?:play[ /]pause|play|pause|resume)(?: (?:the )?(?:music|media|song|video))?",
    "media.next": r"(?:next|skip)(?: (?:track|song))?",
    "media.prev": r"(?:previous|prev|last)(?: (?:track|song))?",
    "kite.undo": r"undo(?: that)?|take me back",
    "kite.repeat": r"again|do that again|one more time",
    "workspace.prev": r"(?:previous|last) workspace|switch back",
    "window.pip": r"(?:make this )?(?:picture in picture|pip)(?: this)?",
    "tab.close": r"close (?:this |the |current )?tab",
    "tab.reopen": r"reopen (?:the )?(?:(?:last )?closed )?tab",
    "tab.new": r"(?:open (?:a )?)?new tab",
    "tab.next": r"(?:switch to (?:the )?)?next tab",
    "tab.prev": r"(?:switch to (?:the )?)?(?:prev|previous|last) tab",
    "browser.back": r"(?:go |browser )?back",
    "browser.forward": r"(?:go |browser )?forward",
    "browser.reload": r"(?:reload|refresh)(?: (?:the |this )?(?:page|tab))?",
    "browser.address": r"(?:focus |open |select )?(?:the )?(?:address bar|url bar)|browser address",
    "browser.find": r"find(?: (?:in|on) (?:this |the )?page)?|browser find",
    "media.mute_tab": r"(?:un)?mute (?:the |this )?(?:video|player|tab)",
    "cruise.stop": r"(?:stop|pause|end|quit|halt) (?:the )?(?:auto[ -]?)?scroll(?:ing)?",
    "keyboard.copy": r"copy(?: (?:this|it|that|selection))?",
    "keyboard.paste": r"paste(?: (?:this|it|that|here|in))?",
    "keyboard.clear": r"(?:delete|clear|erase) (?:it|that|this|all|the text)|dill eat it|select all and delete",
}

_SIMPLE = {name: re.compile(pattern) for name, pattern in _SIMPLE_PATTERNS.items()}
_NUMBER_PATTERN = re.compile(_NUMBER)
_URL_PATTERN = re.compile(_URL, re.IGNORECASE)
_DANGLING = re.compile(r"\b(?:and|then|to|for|on|with|by|the|a|in|at|or|of)$")
_PREFIX = re.compile(
    rf"^(?:(?:(?:hey|okay|ok|yo|yeah|oh|great|cool|alright|nice|awesome|and|also|actually|you know what)(?: {_WAKE})?|{_WAKE}|please|just|uh|um|(?:can|could|would) (?:you|i|we))[, .!?]+)+",
    re.IGNORECASE,
)
_FILLER = re.compile(r"\b(?:uh|um)\b\s*", re.IGNORECASE)
_PLEASE = re.compile(r"[, ]+(?:please|for me|right now)$", re.IGNORECASE)
_MOVE = re.compile(rf"(?:move|send)(?: (?:the (?:current |active )?|this |current |active )?(?:window|app|it|this))? (?:to )?{_WS}(?: (?:and )?(follow(?: it| me)?|switch(?: to it)?))?")
_ZEN_COMMAND = re.compile(rf"(?:open|launch|start) (?:the )?{_ZEN}(?: (?:on |in )?{_WS})?,? "
    r"and (?:then )?(search(?: for)?|go to|open|visit) (.+)", re.IGNORECASE)
_ZEN_SITE = re.compile(rf"open (.+) (?:on|in|with) (?:the )?{_ZEN}(?: (?:on |in )?{_WS})?", re.IGNORECASE)
_SPLIT = re.compile(r"(?:split (.+?) and (.+)|put (.+?) and (.+) side by side)")
_SEARCH_COMMAND = re.compile(r"(?:search(?: (?:the web|online|google))?(?: for)?|google|look up) (.+)", re.IGNORECASE)
_SEARCH_CHAIN = re.compile(r"\bthen\b|[;]|\band (?:open|close|click|type|press|switch|move|search|play|scroll|paste|read|go|volume|brightness|workspace|pause|mute|copy|focus|tab|new|run)\b")
_SITE_SEARCH = re.compile(r"search (youtube music|youtube|github) for (.+)", re.IGNORECASE)
_OPEN_SITE = re.compile(r"(?:open|visit|go to|browse to) (.+)", re.IGNORECASE)
_THEN = re.compile(r"\b(?:and )?then\b", re.IGNORECASE)
_HUNDRED_AND = re.compile(rf"(?<=hundred) and (?={_SMALL}\b)", re.IGNORECASE)
_AND = re.compile(r"\band\b", re.IGNORECASE)
_ORDER = re.compile(r"\b(?:afterwards|before|after)\b|;")
_WORKSPACE = re.compile(rf"(?:(?:switch(?: back| over)?|go(?: back| over)?|jump|change|focus|open(?: up)?)(?: to)? )?{_WS}")
_CANCEL_JOB = re.compile(
    r"(?:cancel|stop) (?:the )?(?:background (?:task|job)|"
    r"(?:installing|downloading) (.+)|(.+?) (?:install|download|job|background (?:task|job)))"
)
_MUTE = re.compile(r"(mute|unmute|toggle mute)(?: (?:the )?(?:audio|sound|volume))?")
_ADJUST = re.compile(r"(louder|quieter|softer|turn it up|turn it down|brighter|dimmer)")
_LEVEL_FIRST = re.compile(rf"({_NUMBER})(?: ?%| percent)? (?:the )?(?:screen )?(volume|sound|brightness)")
_LEVEL = re.compile(rf"(?:(increase|raise|decrease|lower|turn up|turn down|turn|set|make|boost) )?(?:the )?(?:screen )?(volume|sound|brightness)(?: (up|down|to))?(?: (?:by )?({_NUMBER})(?: ?%| percent)?)?")
_TAB = re.compile(rf"(?:switch to |select |go to )?tab (?:number )?({_NUMBER})")
_ZOOM = re.compile(r"(?:browser )?zoom (in|out|reset)|reset zoom")
_SEEK = re.compile(rf"(skip forward|skip back(?:ward)?|rewind|fast forward)(?: ({_NUMBER})(?: seconds?)?)?")
_SCROLL = re.compile(r"scroll (down|up)(?: (a lot|a bit|a little))?")
_PAGE_POS = re.compile(r"(?:go to (?:the )?)?(page down|page up|top of (?:the )?page|bottom of (?:the )?page)")
_CRUISE = re.compile(r"keep scrolling(?: (up|down))?(?: (faster|slower))?")
_SPEED = re.compile(r"(?:scroll |go )?(?:a bit )?(faster|slower)|speed up|slow down")
_SPOKEN_COMBO = re.compile(
    r"(?:(?:press|hit|plus|do|type) )?(?:(control|ctrl|alt|super)(?: plus | )(shift(?: plus | ))?([a-z0-9]|tab|enter|escape|space|backspace|left|right|up|down))",
    re.IGNORECASE,
)
_SINGLE_KEY = re.compile(r"(?:press|hit) (enter|return|escape|esc|tab|space|backspace)", re.IGNORECASE)
_DIRECTION = re.compile(r"(close|focus|swap|move focus) (?:the )?(?:(.+?) (?:(?:which is |that(?:'s| is) )?(?:on|towards|to) )(?:the )?)?(left|right|up|down)(?: window| side)?")
_APP = re.compile(r"(open up|open|launch|start|run|focus(?: on)?|switch(?: back)? to|go(?: back)? to|bring up) (?:it )?(?:the )?(.+)")
_APP_WORKSPACE = re.compile(rf" (?:(?:on|in|at|to) )?{_WS}$")
_NEW_WINDOW = re.compile(r" (?:in |as )?(?:a )?(?:new|separate) window$", re.IGNORECASE)
_HERE = re.compile(r" (?:here|on this workspace|in this workspace)$")


def parse_number(word: str, *, workspace: bool = False) -> int | None:
    word = word.casefold().strip()
    if workspace and word in _WS_VALUES:
        return _WS_VALUES[word]
    if not _NUMBER_PATTERN.fullmatch(word):
        return None
    if word.isdigit():
        value = int(word)
    else:
        prefix, hundred, rest = word.partition("hundred")
        tail = rest.removeprefix(" and ") if hundred else prefix
        value = 100 * bool(hundred) + sum(_VALUES[w] for w in tail.replace("-", " ").split())
    return value if value <= 150 else None


def _site(destination: str) -> str | None:
    if url := SITE_URLS.get(destination.casefold().removesuffix(" homepage")):
        return url
    if _URL_PATTERN.fullmatch(destination):
        return destination if "://" in destination else "https://" + destination
    return None


class CommandRouter:
    def __init__(self, app_index: AppIndex):
        self.apps = app_index

    def is_fast_local(self, transcript: str, context: Any = None) -> bool:
        text = transcript.casefold().rstrip(" .,!?")
        if text == "close" or _DANGLING.search(text):
            return False
        result = self.route(transcript, context)
        if not isinstance(result, LocalAction):
            return False
        return self._complete(result)

    @staticmethod
    def _complete(action: LocalAction) -> bool:
        if action.action == "batch":
            return all(CommandRouter._complete(step) for step in action.args["steps"])
        if action.action in {"web.search", "macro", "skill.replay"}:
            return False
        return action.action != "web.open" or "search" not in action.raw_transcript.casefold().split()

    def route(self, transcript: str, context: Any = None) -> RouteResult:
        return self._route(transcript, context, resolve=True)

    def _route(self, transcript: str, context: Any, *, resolve: bool) -> RouteResult:
        clean = " ".join(transcript.split()).strip(" .,!?")
        clean = _PREFIX.sub("", clean)
        clean = _FILLER.sub("", clean)
        clean = _PLEASE.sub("", clean)
        text = clean.casefold()

        def local(action, tier=0, **args):
            return LocalAction(tier, action, args, transcript)

        def escalate(reason="unknown_intent"):
            return EscalateAction(transcript=transcript, reason=reason, needs_vision=bool(_VISION.search(text)))

        # Keep emergency voice controls available even when a macro has the same name.
        for action in ("kite.stop", "kite.stop_listening", "kite.quit"):
            if _SIMPLE[action].fullmatch(text):
                return local(action)
        if resolve and context is not None and (resolved := context.resolve_followup(text)):
            if resolved.action == "macro" and "steps" in resolved.args:
                steps = [self._route(step, context, resolve=False) for step in resolved.args["steps"]]
                if not steps or not all(isinstance(step, LocalAction) for step in steps):
                    return escalate("compound_command")
                return local("batch", steps=steps)
            return resolved

        if (m := _MOVE.fullmatch(text)) and (n := parse_number(m[1], workspace=True)):
            return local("window.move", workspace=n, follow=bool(m[2]))
        # Only consume a single explicit Zen navigation or search.
        browser = _ZEN_COMMAND.fullmatch(clean)
        site = _ZEN_SITE.fullmatch(clean)
        if browser and _COMPOUND.search(browser[3].casefold()):
            browser = None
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
                args["workspace"] = parse_number(workspace, workspace=True)
                if not args["workspace"]:
                    return escalate("invalid_workspace")
            if verb.casefold().startswith("search"):
                return local("web.search", 0, query=destination, **args)
            if url := _site(destination):
                return local("web.open", 0, url=url, **args)
            if not browser:
                return escalate("unknown_site")

        if m := _SPLIT.fullmatch(text):
            left, right = m[1] or m[3], m[2] or m[4]
            if not _COMPOUND.search(left + " " + right) and self.apps.resolve(left) and self.apps.resolve(right):
                return local("window.split", left=left, right=right)

        # Preserve conjunctions inside numbers and ordinary search queries.
        search = _SEARCH_COMMAND.fullmatch(clean)
        if search and not _SEARCH_CHAIN.search(text):
            if m := _SITE_SEARCH.fullmatch(clean):
                site = m[1].casefold()
                return local("web.open", 1, url=SITE_URLS[site] + _SEARCH[site] + quote_plus(m[2]))
            return local("web.search", 1, query=search[1])
        if m := _OPEN_SITE.fullmatch(clean):
            dest = m[1]
            new_win = False
            if nw := _NEW_WINDOW.search(dest):
                new_win = True
                dest = dest[:nw.start()].strip()
            if url := _site(dest):
                extra = {"new_window": True} if new_win else {}
                return local("web.open", 1, url=url, **extra)

        clauses = _THEN.split(clean)
        if len(clauses) == 1:
            # In "one hundred and twenty", the conjunction belongs to the number.
            numbered = _HUNDRED_AND.sub(" ", clean)
            clauses = _AND.split(numbered)
        if len(clauses) > 1:
            steps = [self._route(c.strip(" ,"), context, resolve=resolve) for c in clauses]
            if not all(isinstance(step, LocalAction) for step in steps):
                return escalate("compound_command")
            # Legacy callers delegate destructive chains to the planner.
            if context is None and any(step.action.startswith("window.close") for step in steps):
                return escalate("compound_command")
            flat = [item for step in steps for item in (step.args["steps"] if step.action == "batch" else [step])]
            return local("batch", steps=flat)
        if _ORDER.search(text):
            return escalate("compound_command")
        if (m := _WORKSPACE.fullmatch(text)) and (n := parse_number(m[1], workspace=True)):
            return local("workspace.switch", workspace=n)
        for action, pattern in _SIMPLE.items():
            if pattern.fullmatch(text):
                return local(action)
        if m := _CANCEL_JOB.fullmatch(text):
            return local("jobs.cancel", query=m[1] or m[2] or "")
        if m := _MUTE.fullmatch(text):
            return local("audio.mute", state={"mute": "1", "unmute": "0", "toggle mute": "toggle"}[m[1]])
        if m := _ADJUST.fullmatch(text):
            kind = "brightness" if text in ("brighter", "dimmer") else "audio"
            return local(kind + ".adjust", delta=5 if text in ("louder", "brighter", "turn it up") else -5)
        if m := _LEVEL_FIRST.fullmatch(text):
            text = f"{m[2]} {m[1]}"
        if m := _LEVEL.fullmatch(text):
            verb, kind, direction, amount = m.groups()
            action = "brightness.adjust" if kind == "brightness" else "audio.adjust"
            value = parse_number(amount) if amount else 5
            if value is None or (value > 100 and kind == "brightness"):
                return escalate("invalid_level")
            if direction == "to" or (not direction and verb in (None, "set", "make", "turn", "boost") and " by " not in text):
                if amount:
                    return local(action, percent=value)
            else:
                down = direction == "down" or verb in ("lower", "decrease", "turn down")
                if verb == "boost" and kind != "brightness":
                    return local(action, delta=value, boost=True)
                return local(action, delta=-value if down else value)

        if (m := _TAB.fullmatch(text)) and (number := parse_number(m[1])) and number <= 9:
            return local("tab.select", number=number)
        if m := _ZOOM.fullmatch(text):
            return local("browser.zoom", direction=m[1] or "reset")
        if m := _SEEK.fullmatch(text):
            seconds = parse_number(m[2]) if m[2] else 10
            if seconds:
                return local("media.seek", seconds=seconds if "forward" in m[1] else -seconds)
        if m := _SCROLL.fullmatch(text):
            if context is None and m[2] != "a lot":
                return escalate("needs_scroll_context")
            mag = 12 if m[2] == "a lot" else (2 if m[2] in ("a bit", "a little") else 3)
            return local("scroll.step", dy=mag * (1 if m[1] == "down" else -1))
        if m := _PAGE_POS.fullmatch(text):
            pos = m[1].replace("the ", "")
            return local("scroll.step", key={"page down": "Page_Down", "page up": "Page_Up",
                                             "top of page": "CTRL+Home", "bottom of page": "CTRL+End"}[pos])
        if m := _CRUISE.fullmatch(text):
            if m[2]:
                return local("cruise.speed", delta=1 if m[2] == "faster" else -1, direction=m[1] or "")
            return local("cruise.scroll", direction=m[1] or "down")
        if m := _SPEED.fullmatch(text):
            word = m[1] or text
            return local("cruise.speed", delta=1 if word in ("faster", "speed up") else -1)
        if m := _SPOKEN_COMBO.fullmatch(text):
            mod = "CTRL" if m[1].lower() in ("control", "ctrl") else m[1].upper()
            shift = "SHIFT+" if m[2] else ""
            key = m[3].upper()
            return local("keyboard.combo", combo=f"{mod}+{shift}{key}")
        if context is not None and (m := _SINGLE_KEY.fullmatch(text)):
            k = {"enter": "Return", "return": "Return", "escape": "Escape", "esc": "Escape",
                 "tab": "Tab", "space": "space", "backspace": "BackSpace"}[m[1].lower()]
            return local("keyboard.combo", combo=k)
        if m := _DIRECTION.fullmatch(text):
            verb, app, direction = m.groups()
            args = {"direction": direction}
            if app and app != "window":
                entry = self.apps.resolve(app)
                if not entry:
                    return escalate("unknown_app")
                args["app_query"] = entry.wm_class
            return local("window." + verb.removeprefix("move ") + "_dir", **args)
        if m := _APP.fullmatch(text):
            verb, query = m.groups()
            args = {}
            if nw := _NEW_WINDOW.search(query):
                args["new_window"] = True
                query = query[:nw.start()].strip()
            if ws := _APP_WORKSPACE.search(query):
                args["workspace"] = parse_number(ws[1], workspace=True)
                if not args["workspace"]:
                    return escalate("invalid_workspace")
                query = query[:ws.start()].strip()
                if not args.get("new_window") and (nw := _NEW_WINDOW.search(query)):
                    args["new_window"] = True
                    query = query[:nw.start()].strip()
            elif here := _HERE.search(query):
                args["current_workspace"] = True
                query = query[:here.start()]
            if app := self.apps.resolve(query):
                action = "app.focus" if verb.startswith(("focus", "switch", "go")) else "app.open"
                return local(action, 1, app=app.desktop_id, **args)
            return escalate("unknown_app")
        return escalate()
