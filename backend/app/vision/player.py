"""A video-only window of a Kick channel, opened and kept by the bot, for the eyes.

Why: a normal browser window shows the stream's page, and the page's chat holds the bot's own lines: the eyes described them and the bot
talked about them again. A window that someone has to keep open and never navigate also fails the moment they use the browser for
something else (it did: the picked window was on Kick's developer settings an hour later). So in ``player`` mode the bot owns its window:
Chrome (or Edge) in its own app window, with its own throw-away profile and no tabs, address bar or extensions, showing Kick's player-only
page (``https://player.kick.com/<channel>``: the video, nothing else). The window is muted, kept painting even when other windows cover it, and
closed again when the eyes are switched off or the bot stops. If it is closed by hand it is opened again.

Only the channel name goes into the address, and only after it has the shape of a Kick channel name; the program is started with a list of
arguments (no shell).
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

KICK_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,24}$")
CREATE_NO_WINDOW = 0x08000000
BROWSER_PROGRAMS = ("chrome.exe", "msedge.exe")
# The player's own header (logo, title, viewer count) and control bar sit at the top and bottom of the window; they are cut off the picture so
# the model describes the video, not the player.
PLAYER_CROP = (0.12, 0.10)  # share of the height removed at the top and at the bottom


def player_url(channel: str) -> str:
    slug = str(channel or "").strip().lower()
    if not KICK_SLUG_RE.match(slug):
        raise ValueError("that is not a Kick channel name")
    return f"https://player.kick.com/{slug}"


def find_browser() -> str | None:
    """Chrome, else Edge (always there on Windows 11): the first that exists."""
    roots = [r for r in (os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")) if r]
    # Chrome in every folder first (a per-user install lives under LOCALAPPDATA, which is searched last), and only then Edge
    for relative in (("Google", "Chrome", "Application", "chrome.exe"), ("Microsoft", "Edge", "Application", "msedge.exe")):
        for root in roots:
            candidate = Path(root).joinpath(*relative)
            if candidate.exists():
                return str(candidate)
    return None


WINDOW_SIZE = (800, 520)


def corner_position(size: tuple[int, int] = WINDOW_SIZE) -> tuple[int, int] | None:
    """Where the bottom right corner of the main screen is, so the window sits out of the way (None where the screen size is unknown)."""
    if os.name != "nt":
        return None
    try:
        import ctypes

        width, height = ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1)
    except (AttributeError, OSError):
        return None
    if width < size[0] + 40 or height < size[1] + 120:
        return None
    return width - size[0] - 20, height - size[1] - 70  # above the taskbar


def player_args(browser: str, channel: str, profile_dir: Path, position: tuple[int, int] | None = None, mute: bool = True) -> list[str]:
    where = [f"--window-position={position[0]},{position[1]}"] if position else []
    sound = ["--mute-audio"] if mute else []  # listening needs the sound: it then plays on this PC
    return [
        browser, f"--app={player_url(channel)}", f"--user-data-dir={profile_dir}",  # its own profile: not the person's sign-ins, history or extensions
        *where, *sound, "--no-first-run", "--no-default-browser-check", "--disable-extensions", f"--window-size={WINDOW_SIZE[0]},{WINDOW_SIZE[1]}",
        "--autoplay-policy=no-user-gesture-required",  # plays without a click
        "--disable-features=CalculateNativeWinOcclusion", "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",  # keep painting when covered
    ]


def kill_tree(pid: int) -> None:
    """Close a browser window and everything it started (taskkill is part of Windows)."""
    if pid and pid > 0:
        result = subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"], capture_output=True, text=True, timeout=15, creationflags=CREATE_NO_WINDOW, check=False)
        if result.returncode != 0:
            logger.warning("taskkill for the video window (pid %s) answered %s: %s", pid, result.returncode, (result.stdout + result.stderr).strip()[:160])
        else:
            logger.info("Closed the video window (pid %s)", pid)


def launch_player(channel: str, profile_dir: Path, browser: str | None = None, mute: bool = True) -> Any:
    """Open the video-only window for this channel. Returns the started process (its ``pid`` owns the window)."""
    exe = browser or find_browser()
    if not exe:
        raise OSError("neither Chrome nor Edge was found on this PC")
    profile_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Opening the video window for %s", channel)
    return subprocess.Popen(player_args(exe, channel, profile_dir, corner_position(), mute), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)


def remove_old_profiles(player_dir: Path, keep: Path) -> int:
    """Delete the browser profiles of earlier windows (tens of megabytes each). One that is still in use cannot be deleted and stays."""
    removed = 0
    for old in player_dir.glob("profile*"):
        if old != keep and old.is_dir():
            shutil.rmtree(old, ignore_errors=True)
            removed += 0 if old.exists() else 1
    return removed


def read_pid(pid_file: Path) -> int:
    try:
        return max(0, int(pid_file.read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        return 0


def close_stale(pid_file: Path, app_of: Any, kill: Any = kill_tree) -> bool:
    """A window left open by a bot that crashed: close it before opening a new one, so windows do not pile up. The recorded process is only
    closed if it is still a browser (a number Windows has reused for something else is left alone)."""
    pid = read_pid(pid_file)
    closed = False
    program = app_of(pid) if pid else ""
    if pid:
        logger.info("A video window from an earlier run is recorded (pid %s, program %r): %s", pid, program, "closing it" if program in BROWSER_PROGRAMS else "leaving it alone")
    if pid and program in BROWSER_PROGRAMS:
        kill(pid)
        closed = True
    try:
        pid_file.unlink()
    except OSError:
        pass
    return closed
