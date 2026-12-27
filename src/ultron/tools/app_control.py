"""App control tools — open and close the user's own applications.

Registered in the ToolRegistry as ``list_apps``, ``open_app`` and
``close_app`` so the modern agent (and anything exporting tools, e.g. MCP)
can launch apps from the desktop menu and bring the user's apps down.

Safety model (mirrors the legacy brain's pc_control):

* ``list_apps`` and ``open_app`` are read-only/low-risk — opening an app
  never deletes files, writes anything or sends data, so it runs without
  confirmation. Only apps the desktop itself exposes (Start Menu shortcuts,
  .app bundles, .desktop files) are matched: no arbitrary binary paths are
  ever launched.
* ``close_app`` kills running processes and can lose unsaved work, so it
  asks the user first (``requires_confirmation=True``) and refuses to close
  anything on a protected list (the desktop itself, shells, Ultron itself).

Launches go through the same platform primitives the rest of the codebase
uses (``os.startfile`` / ``xdg-open`` / ``open`` / ``gio launch``) — never
through ``shell=True``.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

import psutil

from ultron.core.registry import ToolRegistry
from ultron.core.types import ToolResult
from ultron.core.utils import open_path
from ultron.tools._stubs import BaseTool, ToolSpec

_MAC = sys.platform == "darwin"
_LINUX = sys.platform.startswith("linux")

# Names the desktop resolves on Windows without a Start Menu shortcut.
# A fixed allow-list — never a user-supplied path.
_WIN_ALIASES = {
    "notepad": "notepad",
    "calculator": "calc",
    "calc": "calc",
    "paint": "mspaint",
    "files": "explorer",
    "file explorer": "explorer",
    "explorer": "explorer",
    "settings": "ms-settings:",
    "task manager": "taskmgr",
    "cmd": "cmd",
    "command prompt": "cmd",
    "powershell": "powershell",
    "terminal": "wt",
    "vs code": "code",
    "vscode": "code",
    "visual studio code": "code",
}

# Full app names on Linux, tried when no installed app has the spoken name.
_LINUX_ALIASES = {
    "settings": ("system settings",),
    "vs code": ("visual studio code", "code - oss"),
    "vscode": ("visual studio code", "code - oss"),
    "visual studio code": ("visual studio code", "code - oss"),
}

# Never closed: the desktop session itself and programs that run many other
# things. Mirrors the legacy brain's protected set.
_PROTECTED = {
    "system",
    "registry",
    "smss",
    "csrss",
    "wininit",
    "winlogon",
    "services",
    "lsass",
    "svchost",
    "dwm",
    "explorer",
    "fontdrvhost",
    "sihost",
    "ctfmon",
    "conhost",
    "audiodg",
    "python",
    "pythonw",
    "node",
    "uv",
    "ollama",
    "ollama app",
    "llama-server",
    "ultron",
    "msmpeng",
}
_LINUX_PROTECTED = re.compile(
    r"systemd|plasmashell|kwin.*|gnome-shell|xorg|xwayland|sway|hyprland"
    r"|python[\d.]*|(ba|da|fi|z)?sh|env|flatpak|snap|java|electron\d*|gjs|perl|wine.*"
)


# -- helpers --------------------------------------------------------------


def _normalize(name: str) -> str:
    """'The Edge browser', 'Calculator app' -> 'edge', 'calculator'."""
    return re.sub(
        r"^(the|my)\s+|\s+(browser|app|application|program)$",
        "",
        name.lower().strip(),
    ).strip()


def _word_re(key: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(key)}(?!\w)")


def _win_shortcuts() -> dict[str, Path]:
    """App name -> Start Menu shortcut (Windows)."""
    roots = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData"))
        / r"Microsoft\Windows\Start Menu\Programs",
        Path(os.environ.get("APPDATA", ""))
        / r"Microsoft\Windows\Start Menu\Programs",
    ]
    found: dict[str, Path] = {}
    for root in roots:
        if root.exists():
            for lnk in root.rglob("*.lnk"):
                found.setdefault(lnk.stem.lower(), lnk)
    return found


def _mac_apps() -> dict[str, Path]:
    """App name -> .app bundle (macOS). One level only."""
    roots = [
        Path("/Applications"),
        Path("/System/Applications"),
        Path("/Applications/Utilities"),
        Path.home() / "Applications",
    ]
    found: dict[str, Path] = {}
    for root in roots:
        if root.is_dir():
            for app in root.glob("*.app"):
                found.setdefault(app.stem.lower(), app)
    return found


def _linux_dirs() -> list[Path]:
    """Where Linux keeps apps' .desktop files (user's own first)."""
    home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    system = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    dirs = [Path(d) for d in (home, *system.split(":"))]
    return [d / "applications" for d in dirs if d.is_absolute()]


def _linux_entry(path: Path) -> dict[str, str]:
    """The untranslated keys of a .desktop file's main section."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    main = text.partition("[Desktop Entry]")[2].partition("\n[")[0]
    return dict(re.findall(r"^(\w+)[ \t]*=[ \t]*(.*?)[ \t]*$", main, re.M))


def _linux_apps() -> dict[str, Path]:
    """App name -> .desktop path, keyed by Name and GenericName."""
    here = set(filter(None, os.environ.get("XDG_CURRENT_DESKTOP", "").split(":")))
    shown: list[tuple[Path, dict[str, str]]] = []
    for root in _linux_dirs():
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.desktop")):
            entry = _linux_entry(path)
            if (
                entry.get("Type") == "Application"
                and entry.get("Name")
                and "true" not in (entry.get("NoDisplay"), entry.get("Hidden"))
                and not (
                    "OnlyShowIn" in entry
                    and here.isdisjoint(entry["OnlyShowIn"].split(";"))
                )
                and here.isdisjoint(entry.get("NotShowIn", "").split(";"))
            ):
                shown.append((path, entry))
    found: dict[str, Path] = {}
    for key in ("Name", "GenericName"):
        for path, entry in shown:
            if entry.get(key):
                found.setdefault(entry[key].lower(), path)
    return found


def _visible_apps() -> dict[str, Path]:
    """The apps the desktop exposes, by name (lowercase)."""
    if _MAC:
        return _mac_apps()
    if _LINUX:
        return _linux_apps()
    return _win_shortcuts()


def _match(key: str, apps: dict[str, Path]) -> Path | None:
    """The app people mean by *key*: its name, a usual name, or whole words."""
    if not key or key in apps:
        return apps.get(key)
    word = _word_re(key)
    names = [n for n in _LINUX_ALIASES.get(key, ()) if n in apps]
    names += sorted(filter(word.search, apps), key=len)
    return apps[names[0]] if names else None


def _launch(hit: Path) -> None:
    """Open *hit* (Start Menu shortcut, .app bundle, .desktop file)."""
    if hit.suffix == ".desktop":
        # Not xdg-open, which shows the file in an editor. A session of its
        # own keeps the app open when Ultron is stopped with Ctrl+C.
        subprocess.run(
            ["gio", "launch", str(hit)], check=True, start_new_session=True
        )
        return
    open_path(str(hit))


def _matching_processes(key: str) -> Iterable[psutil.Process]:
    """User's running processes matching *key* (never protected ones)."""
    want = key
    exe_targets = {want}
    word = _word_re(want) if len(want) >= 3 else None
    for proc in psutil.process_iter(["name"]):
        try:
            exe = (proc.info["name"] or "").lower().removesuffix(".exe")
            if not exe or exe in _PROTECTED or _LINUX_PROTECTED.fullmatch(exe):
                continue
            if exe in exe_targets or (word and word.search(exe)):
                yield proc
        except (psutil.Error, AttributeError, KeyError):
            continue


# -- tools ------------------------------------------------------------------


@ToolRegistry.register("list_apps")
class AppListTool(BaseTool):
    """List the applications the desktop exposes."""

    tool_id = "list_apps"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="list_apps",
            description=(
                "List the applications installed on this PC (from the desktop menu:"
                " Start Menu shortcuts on Windows, .app bundles on macOS, .desktop"
                " files on Linux). Read-only."
            ),
            parameters={"type": "object", "properties": {}},
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        try:
            apps = sorted(_visible_apps())
        except Exception as exc:
            return ToolResult(
                tool_name="list_apps",
                content=f"Could not list applications: {exc}",
                success=False,
            )
        if not apps:
            return ToolResult(
                tool_name="list_apps",
                content="No applications found on this desktop.",
                success=True,
            )
        return ToolResult(
            tool_name="list_apps",
            content="\n".join(apps),
            success=True,
            metadata={"apps": apps},
        )


@ToolRegistry.register("open_app")
class OpenAppTool(BaseTool):
    """Open an application on the user's PC."""

    tool_id = "open_app"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="open_app",
            description=(
                "Open/launch an app on the user's PC by name (e.g. Chrome, Edge,"
                " Notepad, VS Code, Spotify, Calculator, File Explorer, Settings). Only"
                " apps the desktop exposes are launched; no arbitrary paths."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Name of the app to open (e.g. 'Notepad').",
                    },
                },
                "required": ["name"],
            },
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        raw = str(params.get("name", "")).strip()
        key = _normalize(raw)
        if not key:
            return ToolResult(
                tool_name="open_app",
                content="No app name provided.",
                success=False,
            )
        try:
            # Windows: fixed allow-list target (never a user-supplied path).
            if not _MAC and not _LINUX and key in _WIN_ALIASES:
                open_path(_WIN_ALIASES[key])
                return ToolResult(
                    tool_name="open_app",
                    content=f"Opened {raw}.",
                    success=True,
                )
            apps = _visible_apps()
            hit = _match(key, apps)
            if hit is None:
                return ToolResult(
                    tool_name="open_app",
                    content=f"I couldn't find an app called {raw} on this PC.",
                    success=False,
                )
            _launch(hit)
            return ToolResult(
                tool_name="open_app",
                content=f"Opened {hit.stem}.",
                success=True,
                metadata={"app": hit.stem},
            )
        except Exception as exc:
            return ToolResult(
                tool_name="open_app",
                content=f"Could not open {raw}: {exc}",
                success=False,
            )


@ToolRegistry.register("close_app")
class CloseAppTool(BaseTool):
    """Close a running application on the user's PC."""

    tool_id = "close_app"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="close_app",
            description=(
                "Close a running app by name (asks the user to confirm first; unsaved"
                " work may be lost). The desktop itself, Ultron and other protected"
                " processes are refused."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Name of the app to close (e.g. 'Notepad').",
                    },
                },
                "required": ["name"],
            },
            category="system",
            requires_confirmation=True,
        )

    def execute(self, **params: Any) -> ToolResult:
        raw = str(params.get("name", "")).strip()
        key = _normalize(raw)
        if not key:
            return ToolResult(
                tool_name="close_app",
                content="No app name provided.",
                success=False,
            )
        try:
            procs = list(_matching_processes(key))
        except Exception as exc:
            return ToolResult(
                tool_name="close_app",
                content=f"Could not inspect processes: {exc}",
                success=False,
            )
        if not procs:
            return ToolResult(
                tool_name="close_app",
                content=f"{raw} is not running.",
                success=True,
            )
        for proc in procs:
            try:
                proc.terminate()
            except psutil.Error:
                pass
        gone, alive = psutil.wait_procs(procs, timeout=3.0)
        for proc in alive:
            try:
                proc.kill()
            except psutil.Error:
                pass
        names = sorted(
            {(p.info.get("name") or "?").removesuffix(".exe") for p in procs}
        )
        return ToolResult(
            tool_name="close_app",
            content=(
                f"Closed {raw} ({len(names)} process"
                f"{'es' if len(names) != 1 else ''}: {', '.join(names)})."
            ),
            success=True,
            metadata={"closed": names},
        )


__all__ = ["AppListTool", "OpenAppTool", "CloseAppTool"]
