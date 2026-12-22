"""Detect screen/window sharing (Teams, Zoom, browsers) and active windows on Windows.

- Teams: observes the sharing control bar ("共有コントロール バー") and
  ScreenBorderWindow to resolve either the exact shared window or shared monitor.
- Zoom: observes the floating screen-sharing toolbar to resolve the shared monitor.
- Browsers (Chrome / Edge / Brave / Vivaldi / Firefox — Google Meet, Webex Web,
  Teams Web, Slack Web): observes the floating "is sharing ..." bar to resolve
  the shared monitor.
- Generic fallback: active_foreground_target() resolves whichever non-app window
  the user is currently focusing, enabling one-key capture switching in any app.
"""
from __future__ import annotations

import ctypes
import re

try:
    from ctypes import wintypes
    _u = ctypes.windll.user32
    _k = ctypes.windll.kernel32
    _dwm = ctypes.windll.dwmapi
    AVAILABLE = True
except (AttributeError, ImportError, OSError):   # non-Windows
    AVAILABLE = False

_TEAMS_EXE = {"ms-teams.exe", "teams.exe"}
_ZOOM_EXE = {"zoom.exe"}
_BROWSER_EXE = {"chrome.exe", "msedge.exe", "brave.exe", "vivaldi.exe", "firefox.exe"}
_IGNORED_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "ScreenBorderWindow",
}

_TEAMS_BAR = re.compile(r"共有コントロール\s*バー|sharing\s*control\s*bar", re.I)
_ZOOM_BAR_CLASSES = {"ZPFloatVideoWndClass", "zTscShellWndClass", "ConfMultiTabContentWndClass"}
_ZOOM_BAR_TITLE = re.compile(r"画面の共有中|you are screen sharing|screen sharing", re.I)
_BROWSER_BAR_TITLE = re.compile(
    r"を共有しています|画面を共有中|is sharing your screen|is sharing a window|is sharing a tab",
    re.I,
)

if AVAILABLE:
    _u.MonitorFromWindow.restype = ctypes.c_void_p
    _u.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
    _u.GetMonitorInfoW.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    _u.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    _u.GetAncestor.restype = wintypes.HWND
    _k.OpenProcess.restype = ctypes.c_void_p
    _k.QueryFullProcessImageNameW.argtypes = (
        ctypes.c_void_p, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    _k.CloseHandle.argtypes = (ctypes.c_void_p,)
    _dwm.DwmGetWindowAttribute.argtypes = (
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", ctypes.c_long * 4),
        ("rcWork", ctypes.c_long * 4),
        ("dwFlags", ctypes.c_ulong),
    ]


def classify_share_bar(exe_name: str, class_name: str, title: str) -> str | None:
    """Return 'teams' | 'zoom' | 'browser' if a visible window looks like a sharing bar."""
    exe = (exe_name or "").lower()
    cls = class_name or ""
    txt = title or ""
    if exe in _TEAMS_EXE and _TEAMS_BAR.search(txt):
        return "teams"
    if exe in _ZOOM_EXE and (_ZOOM_BAR_TITLE.search(txt) or (cls in _ZOOM_BAR_CLASSES and txt)):
        return "zoom"
    if exe in _BROWSER_EXE and _BROWSER_BAR_TITLE.search(txt):
        return "browser"
    return None


def _exe_name(pid: int) -> str:
    handle = _k.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(260)
        size = wintypes.DWORD(260)
        _k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
        return buf.value.rsplit("\\", 1)[-1].lower()
    finally:
        _k.CloseHandle(handle)


def _text(hwnd: int, getter, size: int = 256) -> str:
    buf = ctypes.create_unicode_buffer(size)
    getter(wintypes.HWND(hwnd), buf, size)
    return buf.value


def _rect_of(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    # DWMWA_EXTENDED_FRAME_BOUNDS excludes invisible resize borders on Win 10/11.
    if _dwm.DwmGetWindowAttribute(wintypes.HWND(hwnd), 9, ctypes.byref(rect), ctypes.sizeof(rect)):
        _u.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def monitor_rect_of(hwnd: int) -> dict:
    """The monitor holding hwnd, as an mss-style rect (physical pixels)."""
    mon = _u.MonitorFromWindow(wintypes.HWND(hwnd), 2)   # MONITOR_DEFAULTTONEAREST
    info = _MONITORINFO()
    info.cbSize = ctypes.sizeof(info)
    if not mon or not _u.GetMonitorInfoW(mon, ctypes.byref(info)):
        raise OSError("GetMonitorInfoW failed")
    left, top, right, bottom = info.rcMonitor
    return {"left": left, "top": top, "width": right - left, "height": bottom - top}


def find_share_bar() -> tuple[str, int] | None:
    """Return (provider, hwnd) for a visible Teams/Zoom/browser sharing bar, or None."""
    if not AVAILABLE:
        return None
    found: list[tuple[str, int]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        if not _u.IsWindowVisible(hwnd):
            return True
        title = _text(int(hwnd), _u.GetWindowTextW)
        if not title:
            return True
        cls = _text(int(hwnd), _u.GetClassNameW, 128)
        pid = wintypes.DWORD()
        _u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        provider = classify_share_bar(_exe_name(pid.value), cls, title)
        if provider is not None:
            found.append((provider, int(hwnd)))
            if provider == "teams":
                return False
        return True

    _u.EnumWindows(visit, 0)
    if not found:
        return None
    # Prefer Teams (supports exact window border) over monitor-only detectors.
    found.sort(key=lambda item: 0 if item[0] == "teams" else 1)
    return found[0]


def find_teams_share_border() -> tuple[int, int, int, int] | None:
    """Bounds (l, t, r, b) of the Teams ScreenBorderWindow, or None."""
    if not AVAILABLE:
        return None
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        if _u.IsWindowVisible(hwnd) and _text(int(hwnd), _u.GetClassNameW, 128) == "ScreenBorderWindow":
            pid = wintypes.DWORD()
            _u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if _exe_name(pid.value) in _TEAMS_EXE:
                found.append(_rect_of(int(hwnd)))
                return False
        return True

    _u.EnumWindows(visit, 0)
    return found[0] if found else None


def _close(a, b, tolerance: int) -> bool:
    return all(abs(x - y) <= tolerance for x, y in zip(a, b))


def find_shared_window(border: tuple[int, int, int, int], tolerance: int = 24):
    """(title, hwnd) of the top-most window whose bounds match the share frame."""
    if not AVAILABLE:
        return None
    found = []
    own = _k.GetCurrentProcessId()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        if not _u.IsWindowVisible(hwnd) or _u.IsIconic(hwnd):
            return True
        cloaked = wintypes.DWORD()
        _dwm.DwmGetWindowAttribute(wintypes.HWND(hwnd), 14, ctypes.byref(cloaked), 4)
        title = _text(int(hwnd), _u.GetWindowTextW)
        if cloaked.value or not title or _text(int(hwnd), _u.GetClassNameW, 128) in _IGNORED_CLASSES:
            return True
        pid = wintypes.DWORD()
        _u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == own or _TEAMS_BAR.search(title):
            return True
        if _close(_rect_of(int(hwnd)), border, tolerance):
            found.append((title, int(hwnd)))
            return False
        return True

    _u.EnumWindows(visit, 0)
    return found[0] if found else None


def detect_share_source():
    """Return ('window', (title, hwnd)) or ('monitor', rect) while sharing, else None."""
    hit = find_share_bar()
    if hit is None:
        return None
    provider, bar_hwnd = hit
    try:
        monitor = monitor_rect_of(bar_hwnd)
    except OSError:
        return None
    if provider == "teams":
        border = find_teams_share_border()
        if border is not None:
            full = (
                monitor["left"], monitor["top"],
                monitor["left"] + monitor["width"], monitor["top"] + monitor["height"],
            )
            if not _close(border, full, 8):
                window = find_shared_window(border)
                if window is not None:
                    return ("window", window)
    return ("monitor", monitor)


def active_foreground_target(exclude_pids=()):
    """Return ('window', (title, hwnd)) for the current foreground window, or None.

    Ignores GijirokuStudio's own windows, desktop/taskbar shells, and sharing bars
    so a global hotkey can switch capture to whatever document/app the user is viewing.
    """
    if not AVAILABLE:
        return None
    hwnd = _u.GetForegroundWindow()
    if not hwnd:
        return None
    root_hwnd = _u.GetAncestor(wintypes.HWND(hwnd), 2) or hwnd  # GA_ROOT
    h = int(root_hwnd)
    if not _u.IsWindowVisible(wintypes.HWND(h)) or _u.IsIconic(wintypes.HWND(h)):
        return None
    cloaked = wintypes.DWORD()
    _dwm.DwmGetWindowAttribute(wintypes.HWND(h), 14, ctypes.byref(cloaked), 4)
    if cloaked.value:
        return None
    cls = _text(h, _u.GetClassNameW, 128)
    title = _text(h, _u.GetWindowTextW)
    if not title or cls in _IGNORED_CLASSES:
        return None
    pid = wintypes.DWORD()
    _u.GetWindowThreadProcessId(wintypes.HWND(h), ctypes.byref(pid))
    ignored = {_k.GetCurrentProcessId(), *exclude_pids}
    if pid.value in ignored:
        return None
    if classify_share_bar(_exe_name(pid.value), cls, title) is not None:
        return None
    return ("window", (title, h))
