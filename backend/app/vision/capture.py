"""Taking a picture of ONE window of this PC (Windows GDI through ctypes; nothing to install).

The bot never looks at the whole screen: the screen also shows everything else you have open (messages, other tabs, passwords). It looks at
the one window you pick in the panel, using that window's handle, so it keeps working while a browser's tab title changes. ``PrintWindow``
draws that window only, even when other windows are on top of it (it must not be minimized). If a window cannot be captured (some
hardware-drawn full-screen games give a black frame) the answer is an error, never a fallback to the screen. Prefer OBS (``obs.py``): it
gives exactly what viewers see.
"""
from __future__ import annotations

import sys

from .imaging import bgra_to_png, looks_blank

BROWSERS = frozenset({"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe"})
MAX_WINDOWS = 40
MIN_SIDE = 64


class CaptureError(Exception):
    """A picture could not be taken; the message is safe to show in the panel."""


class BlankPicture(CaptureError):
    """The window was captured but is all one colour (a black video, a hardware-drawn full-screen window, or a page still loading)."""


def _win32():  # noqa: ANN202
    if sys.platform != "win32":
        raise CaptureError("window capture only works on Windows")
    import ctypes
    from ctypes import wintypes

    return ctypes, wintypes


def _pid_of(hwnd: int) -> int:
    ctypes, wintypes = _win32()
    pid = wintypes.DWORD(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _app_of(pid: int) -> str:
    """The program's file name (chrome.exe), or '' when Windows will not say."""
    ctypes, wintypes = _win32()
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        return buf.value.replace("/", "\\").rsplit("\\", 1)[-1].lower()
    finally:
        kernel32.CloseHandle(handle)


def _title_of(hwnd: int) -> str:
    ctypes, _ = _win32()
    user32 = ctypes.windll.user32
    n = user32.GetWindowTextLengthW(hwnd)
    if not n:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _is_candidate(hwnd: int) -> bool:
    """A window a person would call 'a window': visible, not minimized, not a tool palette, not hidden by Windows, big enough."""
    ctypes, wintypes = _win32()
    user32 = ctypes.windll.user32
    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
        return False
    if user32.GetWindowLongW(hwnd, -20) & 0x80:  # GWL_EXSTYLE & WS_EX_TOOLWINDOW
        return False
    cloaked = ctypes.c_int(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))  # DWMWA_CLOAKED
    except (AttributeError, OSError):
        pass
    if cloaked.value:  # a modern-app window that exists but is not on any screen
        return False
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.right - rect.left >= MIN_SIDE and rect.bottom - rect.top >= MIN_SIDE


def list_windows() -> list[dict]:
    """The windows that can be picked, browsers first: ``[{"id", "title", "app", "browser"}]``. Titles can be private (a tab's title), so this is
    only ever returned to a signed-in admin who asked for it (never put in the status the panel polls)."""
    ctypes, wintypes = _win32()
    user32 = ctypes.windll.user32
    found: list[dict] = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def each(hwnd, _lparam):  # noqa: ANN001, ANN202
        if hwnd and _is_candidate(hwnd):
            title = " ".join(_title_of(hwnd).split())
            if title:
                pid = _pid_of(hwnd)
                app = _app_of(pid)
                found.append({"id": int(hwnd), "title": title[:80], "app": app, "browser": app in BROWSERS, "pid": pid})
        return True

    user32.EnumWindows(proc(each), 0)
    found.sort(key=lambda w: (not w["browser"], w["title"].casefold()))
    return found[:MAX_WINDOWS]


def window_pid(hwnd: int) -> int:
    """The program that owns this window, or 0 if the window is gone. A picked window is remembered as (handle, program): a handle that
    Windows later gives to another program's window is then not mistaken for the one you picked."""
    ctypes, _ = _win32()
    return _pid_of(hwnd) if hwnd and ctypes.windll.user32.IsWindow(hwnd) else 0


def _find_window(needle: str):  # noqa: ANN202
    ctypes, wintypes = _win32()
    user32 = ctypes.windll.user32
    found: list[int] = []
    wanted = needle.casefold()
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def each(hwnd, _lparam):  # noqa: ANN001, ANN202
        if hwnd and _is_candidate(hwnd) and wanted in _title_of(hwnd).casefold():
            found.append(int(hwnd))
        return True

    user32.EnumWindows(proc(each), 0)
    return found[0] if found else None


def capture_png(window: str = "", max_width: int = 960) -> bytes:
    """PNG of the first visible window whose title contains ``window``. Without a name there is nothing to look at."""
    if not window.strip():
        raise CaptureError("no window is chosen: pick the window to look at in the panel")
    hwnd = _find_window(window.strip())
    if hwnd is None:
        raise CaptureError(f"no open window has '{window.strip()[:40]}' in its title")
    return _grab(hwnd, max_width)


def capture_window_png(hwnd: int, pid: int = 0, max_width: int = 960, crop: tuple[float, float] = (0.0, 0.0)) -> bytes:
    """PNG of the window with this handle (as long as it still belongs to the same program, ``pid``). ``crop``: share of the height to cut
    off at the top and at the bottom (the player's own header and controls)."""
    ctypes, _ = _win32()
    if not hwnd or not ctypes.windll.user32.IsWindow(hwnd):
        raise CaptureError("the window you picked is closed: pick it again")
    if pid and _pid_of(hwnd) != pid:
        raise CaptureError("the window you picked is gone (its handle now belongs to something else): pick it again")
    return _grab(hwnd, max_width, crop)


def _grab(hwnd: int, max_width: int, crop: tuple[float, float] = (0.0, 0.0)) -> bytes:
    ctypes, wintypes = _win32()
    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # real pixels, not scaled ones
    except Exception:  # noqa: BLE001 - older Windows
        user32.SetProcessDPIAware()
    if user32.IsIconic(hwnd):
        raise CaptureError("that window is minimized: bring it back (it may stay behind other windows, just not minimized)")
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width < MIN_SIDE or height < MIN_SIDE:
        raise CaptureError("the window is too small to look at")

    screen_dc = user32.GetDC(0)
    memory_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
    try:
        gdi32.SelectObject(memory_dc, bitmap)
        if not user32.PrintWindow(hwnd, memory_dc, 2):  # 2 = PW_RENDERFULLCONTENT (also windows drawn by the GPU)
            raise CaptureError("Windows would not give a picture of that window")

        class Header(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG), ("planes", wintypes.WORD),
                        ("bits", wintypes.WORD), ("compression", wintypes.DWORD), ("image", wintypes.DWORD),
                        ("xppm", wintypes.LONG), ("yppm", wintypes.LONG), ("used", wintypes.DWORD), ("important", wintypes.DWORD)]

        info = Header(ctypes.sizeof(Header), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)  # a negative height means top-down rows
        buffer = ctypes.create_string_buffer(width * height * 4)
        if not gdi32.GetDIBits(memory_dc, bitmap, 0, height, buffer, ctypes.byref(info), 0):
            raise CaptureError("could not read the picture's pixels")
        pixels = buffer.raw
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(0, screen_dc)
    top, bottom = max(0, int(height * crop[0])), max(0, int(height * crop[1]))
    if top or bottom:
        if height - top - bottom < MIN_SIDE:
            raise CaptureError("the window is too small to look at")
        pixels = pixels[top * width * 4:(height - bottom) * width * 4]  # whole rows only: a plain slice
        height -= top + bottom
    if looks_blank(pixels):
        raise BlankPicture("the picture is blank (a black video, a page still loading, or a hardware-drawn full-screen window): use OBS instead")
    return bgra_to_png(width, height, pixels, max_width)


def program_of(pid: int) -> str:
    """The program file name that owns a process (chrome.exe), or '' when Windows will not say."""
    return _app_of(pid) if pid else ""
