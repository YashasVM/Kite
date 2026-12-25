"""Compact, local observations for the desktop controller."""

import asyncio
import re
from typing import Any
from urllib.parse import urlsplit

from kite.protocol import DesktopSnapshot

_CATEGORIES = {
    "browser": ("zen", "firefox", "chromium", "chrome", "brave", "vivaldi", "edge", "librewolf"),
    "terminal": ("terminal", "alacritty", "kitty", "foot", "ghostty", "wezterm", "konsole", "xterm"),
    "editor": ("code", "cursor", "zed", "nvim", "neovim", "emacs", "sublime", "jetbrains", "gedit"),
    "chat": ("slack", "discord", "vesktop", "telegram", "signal", "element", "whatsapp"),
    "media": ("spotify", "vlc", "mpv", "rhythmbox", "player"),
    "files": ("nautilus", "dolphin", "thunar", "nemo", "pcmanfm", "files"),
}
_SITES = {
    "youtube_music": ("music.youtube.com",),
    "youtube": ("youtube.com", "youtu.be"),
    "github": ("github.com",),
    "gmail": ("mail.google.com", "gmail.com"),
    "twitter": ("twitter.com", "x.com"),
    "docs": ("docs.google.com", "sheets.google.com", "slides.google.com"),
    "slack": ("slack.com",),
    "discord": ("discord.com", "discordapp.com"),
}
_HINTS = {
    "browser": "CTRL+L=address, CTRL+W=close tab, CTRL+T=new tab, CTRL+SHIFT+T=reopen tab, CTRL+1..8=tab N, ALT+LEFT=back",
    "terminal": "CTRL+SHIFT+C/V=copy/paste, CTRL+R=history",
    "editor": "CTRL+S=save, CTRL+F=find",
    "files": "CTRL+L=location, CTRL+H=hidden files, F2=rename",
    "youtube": "k=play/pause, m=mute, f=fullscreen, /=search, j/l=±10s, 0-9=jump 0%-90%",
    "youtube_music": "SPACE=play/pause, /=search",
    "github": "/=search, t=find file in repository",
    "gmail": "CTRL+ENTER=send draft",
    "twitter": "/=search, j/k=next/previous post",
    "docs": "CTRL+F=find, CTRL+ALT+M=comment",
    "slack": "CTRL+K=quick switcher",
    "discord": "CTRL+K=quick switcher",
}
_SECRET = re.compile(
    r"private[ _-]?key|p[a@]ss(?:w[o0]rd|wd|phrase)|\bpwd\b|\bbearer\b|\bbasic\s+\S{8,}|"
    r"api[ _-]?key|secret|(?:auth|access|refresh|id)[ _-]?token|"
    r"\b(?:token|authorization|signature|key|auth|pass)\b[\"']?\s*[=:]|"
    r"\b(?:sk[-_]|pk_(?:live|test)_|gh[pousr]_|github_pat_|xox[baprs]-|AKIA|ASIA|AIza|glpat-)"
    r"[\w-]{5,}|\beyJ[\w-]*\.[\w-]+\.[\w-]*|"
    r"https?://[^/\s]+@|[A-Za-z0-9_+-]{32,}={0,2}",
    re.I,
)


def _preview(text: str) -> str:
    if not text or len(text) > 200 or not text.strip() or _SECRET.search(text):
        return ""
    if any(not c.isprintable() and c not in "\n\r\t" for c in text):
        return ""
    # Unlabelled single-word credentials often mix letters, digits and symbols.
    if (len(text) >= 8 and not any(c.isspace() for c in text)
            and not text.lower().startswith(("http://", "https://"))
            and re.search(r"[a-zA-Z]", text) and re.search(r"\d", text)
            and (len(text) >= 16 or re.search(r"[^\w]", text))):
        return ""
    return text


async def read_clipboard_preview(timeout: float = 0.08) -> str:
    """Bound both time and bytes. Never truncate a possible credential into a preview."""
    proc = None
    try:
        async with asyncio.timeout(timeout):
            proc = await asyncio.create_subprocess_exec(
                "wl-paste", "--no-newline", "--type", "text/plain",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=1024,
            )
            try:
                await proc.stdout.readexactly(801)  # 200 UTF-8 characters at most.
                return ""
            except asyncio.IncompleteReadError as exc:
                data = exc.partial
            if await proc.wait():
                return ""
            return _preview(data.decode("utf-8"))
    except (OSError, TimeoutError, UnicodeError):
        return ""
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                async with asyncio.timeout(0.02):
                    await proc.communicate()
            except (OSError, TimeoutError):
                pass


def _site(title: str, tabs: str) -> str:
    for line in tabs.splitlines():
        if not line.startswith("*"):
            continue
        try:
            host = urlsplit(line.split()[-1]).hostname
        except ValueError:
            continue
        if host:
            return next((site for site, domains in _SITES.items()
                         if any(host == d or host.endswith("." + d) for d in domains)), "other")
    title = title.casefold()
    if "youtube music" in title:
        return "youtube_music"
    if "google docs" in title or "google sheets" in title or "google slides" in title:
        return "docs"
    if re.search(r"(?:^| / )x(?:$| [—-])", title):
        return "twitter"
    return next((site for site in _SITES if re.search(rf"\b{site}\b", title)), "other")


def detect_app_context(snap: DesktopSnapshot, browser_tabs: str = "") -> dict[str, Any]:
    window = next((w for w in snap.windows if w.address == snap.active_window), None)
    app = window.app_class if window else ""
    title = " ".join(window.title.split())[:160] if window else ""
    name = app.casefold()
    category = next((kind for kind, names in _CATEGORIES.items()
                     if any(part in name for part in names)), "other")
    site = "other"
    if category == "browser":
        site = _site(title, browser_tabs if "zen" in name else "")
    elif category == "chat":
        if "slack" in name:
            site = "slack"
        elif "discord" in name or "vesktop" in name:
            site = "discord"
    shortcuts = _HINTS.get(category, "")
    if site in _HINTS:
        shortcuts = ", ".join(filter(None, (_HINTS[site], shortcuts)))
    elif category == "editor" and any(n in name for n in ("code", "cursor", "zed")):
        shortcuts += ", CTRL+P=open file, CTRL+SHIFT+P=commands"
    elif category == "media":
        if "mpv" in name or "vlc" in name:
            shortcuts = "SPACE=play/pause, f=fullscreen, m=mute"
        elif "spotify" in name:
            shortcuts = "SPACE=play/pause, CTRL+L=search"
    return dict(app_class=app, title=title, category=category, site=site, shortcuts=shortcuts)


def enrich_snapshot(desktop_text, *, snap=None, ui_elements="", browser_tabs="",
                    clipboard="", working_memory=None) -> dict[str, Any]:
    observation = {"desktop": desktop_text}
    if snap is not None:
        observation["active_app"] = detect_app_context(snap, browser_tabs)
    if ui_elements:
        observation["ui_elements"] = ui_elements
    if browser_tabs:
        observation["browser_tabs"] = browser_tabs
    if preview := _preview(clipboard):
        observation["clipboard_preview"] = preview
    if working_memory:
        observation["working_memory"] = working_memory
    return observation


class DesktopContextBuilder:
    """Stateless helpers usable independently or together in a snapshot callback."""

    detect_app_context = staticmethod(detect_app_context)
    read_clipboard_preview = staticmethod(read_clipboard_preview)
    enrich_snapshot = staticmethod(enrich_snapshot)
