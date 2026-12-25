"""Index installed XDG launchers once, respecting user overrides."""

import os
import re
import shlex
from configparser import ConfigParser, Error
from dataclasses import dataclass
from pathlib import Path
from shutil import which

from rapidfuzz import fuzz, process

ZEN_ALIASES = ("zen", "zen browser", "browser", "web browser", "zenbrosen",
               "zen bowser", "zen brother", "sen browser")


def normalize(text: str) -> str:
    return " ".join(re.sub(r"[\W_]+", " ", text.casefold()).split())


@dataclass(frozen=True, slots=True)
class AppEntry:
    desktop_id: str
    name: str
    argv: tuple[str, ...]
    wm_class: str

    def launch_command(self, new_window: bool = False) -> str:
        args = list(self.argv)
        if new_window and self.desktop_id == "zen.desktop":
            args.append("--blank-window")
        elif new_window and self.desktop_id == "chromium.desktop":
            args.append("--new-window")
        return shlex.join(args)


def _read_entry(path: Path, desktop_id: str) -> AppEntry | None:
    config = ConfigParser(interpolation=None, strict=False)
    try:
        config.read(path, encoding="utf-8")
        entry = config["Desktop Entry"]
        if entry.get("Type") != "Application" or entry.getboolean("Hidden", False) or entry.getboolean("NoDisplay", False):
            return None
        if entry.get("TryExec") and not which(entry["TryExec"]):
            return None
        name = entry["Name"]
        args = []
        for arg in shlex.split(entry["Exec"]):
            if arg == "%i":
                if entry.get("Icon"):
                    args.extend(["--icon", entry["Icon"]])
            elif arg not in ("%f", "%F", "%u", "%U"):
                args.append(arg.replace("%c", name).replace("%k", str(path)).replace("%%", "%"))
        if not args:
            return None
        if entry.getboolean("Terminal", False):
            args.insert(0, "xdg-terminal-exec")
        wm_class = entry.get("StartupWMClass") or path.stem.split(".")[-1]
        return AppEntry(desktop_id, name, tuple(args), wm_class)
    except (Error, KeyError, ValueError, OSError):
        return None


class AppIndex:
    def __init__(self):
        self.entries: dict[str, AppEntry] = {}
        self.names: dict[str, AppEntry] = {}
        self.scan()

    def scan(self):
        self.entries.clear()
        self.names.clear()
        home = os.getenv("XDG_DATA_HOME") or str(Path.home() / ".local/share")
        dirs = os.getenv("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
        seen = set()
        for root in [home, *dirs.split(":")]:
            if not root:
                continue
            directory = Path(root) / "applications"
            for path in sorted(directory.rglob("*.desktop")):
                desktop_id = "-".join(path.relative_to(directory).parts)
                if desktop_id in seen:
                    continue
                seen.add(desktop_id)
                app = _read_entry(path, desktop_id)
                if app:
                    self.entries[desktop_id] = app
                    for label in (app.name, path.stem):
                        self.names.setdefault(normalize(label), app)

        for aliases, ids in (
            (ZEN_ALIASES, ("zen", "zen-browser")),
            (("terminal", "foot", "shell"), ("foot",)),
            (("chrome", "chromium", "google chrome"), ("chromium",)),
            (("files", "explorer", "file manager", "file explorer"), ("folio", "org.gnome.Nautilus", "thunar", "org.kde.dolphin", "nemo", "pcmanfm")),
            (("code", "vs code", "visual studio code"), ("code", "code-oss")),
            (("t3 code", "t three code", "t3", "t3code"), ("com.t3tools.T3Code", "t3-code", "t3-code-nightly")),
            (("spotify",), ("spotify", "com.spotify.Client")),
            (("discord",), ("discord", "Discord", "com.discordapp.Discord")),
            (("slack",), ("slack", "com.slack.Slack")),
            (("obsidian",), ("obsidian", "md.obsidian.Obsidian")),
            (("alacritty",), ("Alacritty", "alacritty", "org.alacritty.Alacritty")),
            (("kitty",), ("kitty", "net.kovidgoyal.kitty")),
            (("ghostty", "ghost tea"), ("com.mitchellh.ghostty", "ghostty")),
            (("firefox", "fire fox"), ("firefox", "org.mozilla.firefox")),
            (("brave", "brave browser"), ("brave-browser", "brave", "com.brave.Browser")),
            (("cursor", "cursor editor"), ("cursor", "Cursor")),
            (("steam",), ("steam", "com.valvesoftware.Steam")),
            (("vlc", "vlc media player"), ("vlc", "org.videolan.VLC")),
            (("mpv", "mpv player"), ("mpv", "io.mpv.Mpv")),
            (("gimp",), ("gimp", "org.gimp.GIMP")),
            (("blender",), ("blender", "org.blender.Blender")),
            (("obs", "obs studio", "obvious"), ("com.obsproject.Studio", "obs")),
            (("youtube music", "yt music"), ("YouTube Music", "youtube-music", "com.github.th_ch.youtube_music")),
            (("calculator", "calc"), ("omacalc", "org.gnome.Calculator", "kcalc")),
            (("text editor", "editor"), ("omarchy-launch-editor", "org.gnome.TextEditor", "nvim")),
        ):
            for stem in ids:
                if app := self.entries.get(stem + ".desktop"):
                    self.names.update(dict.fromkeys(aliases, app))
                    break

    def resolve(self, query: str) -> AppEntry | None:
        if query in self.entries:
            return self.entries[query]
        key = normalize(query)
        if not key:
            return None
        if key in self.names:
            return self.names[key]
        match = process.extractOne(key, self.names.keys(), scorer=fuzz.ratio, score_cutoff=85)
        return self.names[match[0]] if match else None
