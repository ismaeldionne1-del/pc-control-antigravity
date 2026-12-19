#!/usr/bin/env python3
"""Zero-dependency Windows PC control MCP server (JSON-RPC 2.0 over stdio).

Uses native Win32 APIs via ctypes for screenshots, mouse/keyboard input,
window management, clipboard access, and safe application launching.
"""

from __future__ import annotations

import atexit
import base64
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import os
import shutil
import struct
import subprocess
import sys
import time
from typing import Any, Callable
import unicodedata
import zlib

try:
    import psutil  # type: ignore[import-not-found]
except ImportError:
    psutil = None


# ---------------------------------------------------------------------------
# Constants & Exceptions
# ---------------------------------------------------------------------------

SERVER_NAME = "pc-control-server"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
AUDIT_LOG_PATH = Path(__file__).resolve().parent / "pc_control_audit.log"

FAILSAFE_ENABLED = os.environ.get("PC_CONTROL_FAILSAFE", "1") != "0"

# Win32 SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

# Win32 System Metrics
SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# Win32 GDI constants
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
BI_RGB = 0
DIB_RGB_COLORS = 0
COLORONCOLOR = 3
HALFTONE = 4

# Win32 Window constants
SW_MAXIMIZE = 3
SW_SHOW = 5
SW_MINIMIZE = 6
SW_RESTORE = 9
WM_CLOSE = 0x0010
ASFW_ANY = 0xFFFFFFFF

# Win32 Display / Monitor constants
MONITORINFOF_PRIMARY = 0x00000001
ENUM_CURRENT_SETTINGS = 0xFFFFFFFF

# Win32 Clipboard / Global memory constants
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

# Win32 Process constants
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# PNG signature
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class FailsafeTriggeredError(RuntimeError):
    """Raised when the cursor is positioned in the top-left failsafe corner."""


# ---------------------------------------------------------------------------
# Win32 ctypes Structures
# ---------------------------------------------------------------------------

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_input",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_input", _INPUT_UNION),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


class _DEVMODE_PRINTER(ctypes.Structure):
    _fields_ = [
        ("dmOrientation", ctypes.c_short),
        ("dmPaperSize", ctypes.c_short),
        ("dmPaperLength", ctypes.c_short),
        ("dmPaperWidth", ctypes.c_short),
        ("dmScale", ctypes.c_short),
        ("dmCopies", ctypes.c_short),
        ("dmDefaultSource", ctypes.c_short),
        ("dmPrintQuality", ctypes.c_short),
    ]


class _DEVMODE_DISPLAY(ctypes.Structure):
    _fields_ = [
        ("dmPosition", wintypes.POINT),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
    ]


class _DEVMODE_UNION1(ctypes.Union):
    _anonymous_ = ("_printer", "_display")
    _fields_ = [
        ("_printer", _DEVMODE_PRINTER),
        ("_display", _DEVMODE_DISPLAY),
    ]


class _DEVMODE_UNION2(ctypes.Union):
    _fields_ = [
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmNup", wintypes.DWORD),
    ]


class DEVMODEW(ctypes.Structure):
    _anonymous_ = ("_u1", "_u2")
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("_u1", _DEVMODE_UNION1),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("_u2", _DEVMODE_UNION2),
        ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


# ---------------------------------------------------------------------------
# Virtual Key Mapping
# ---------------------------------------------------------------------------

VK_MAP: dict[str, int] = {
    # Modifiers
    "ctrl": 0x11,
    "control": 0x11,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "alt": 0x12,
    "menu": 0x12,
    "lalt": 0xA4,
    "ralt": 0xA5,
    "shift": 0x10,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
    "meta": 0x5B,
    "rwin": 0x5C,
    # Control / whitespace / editing
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "bs": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "ins": 0x2D,
    # Navigation
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    # Lock / system
    "capslock": 0x14,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "printscreen": 0x2C,
    "prtsc": 0x2C,
    "pause": 0x13,
    "apps": 0x5D,
    # Media & volume
    "volume_mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "media_stop": 0xB2,
    "media_play_pause": 0xB3,
    # Basic OEM punctuation (US layout VK codes)
    "-": 0xBD,
    "=": 0xBB,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    ";": 0xBA,
    "'": 0xDE,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    "`": 0xC0,
}

# Function keys f1..f24
for _i in range(1, 25):
    VK_MAP[f"f{_i}"] = 0x70 + (_i - 1)

# Letters a..z
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_ch] = ord(_ch.upper())

# Digits 0..9
for _ch in "0123456789":
    VK_MAP[_ch] = ord(_ch)

EXTENDED_VKS: frozenset[int] = frozenset(
    {
        0xA3,  # rctrl
        0xA5,  # ralt
        0x5B,  # lwin
        0x5C,  # rwin
        0x2D,  # insert
        0x2E,  # delete
        0x24,  # home
        0x23,  # end
        0x21,  # pageup
        0x22,  # pagedown
        0x25,  # left
        0x26,  # up
        0x27,  # right
        0x28,  # down
        0x5D,  # apps
        0x2C,  # printscreen
        0xAD,  # volume_mute
        0xAE,  # volume_down
        0xAF,  # volume_up
        0xB0,  # media_next
        0xB1,  # media_prev
        0xB2,  # media_stop
        0xB3,  # media_play_pause
    }
)


# ---------------------------------------------------------------------------
# Win32 DLL Loading, Strict 64-bit Typing & DPI Awareness
# ---------------------------------------------------------------------------

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    wintypes.LPARAM,
)

user32: Any = None
gdi32: Any = None
kernel32: Any = None
shcore: Any = None


def _init_win32() -> None:
    """Load Win32 DLLs with strict 64-bit argtypes/restype and enable DPI awareness."""
    global user32, gdi32, kernel32, shcore

    if sys.platform != "win32":
        return

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
    except OSError:
        shcore = None

    # --- DPI awareness (Per-Monitor V2 -> Per-Monitor -> System) ---
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if not user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            raise OSError("SetProcessDpiAwarenessContext returned FALSE")
    except Exception:
        try:
            if shcore is None:
                raise OSError("shcore unavailable")
            shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
            shcore.SetProcessDpiAwareness.restype = ctypes.c_long
            hr = shcore.SetProcessDpiAwareness(2)
            if hr != 0:
                raise OSError(f"SetProcessDpiAwareness HRESULT={hr}")
        except Exception:
            try:
                user32.SetProcessDPIAware.argtypes = []
                user32.SetProcessDPIAware.restype = wintypes.BOOL
                user32.SetProcessDPIAware()
            except Exception:
                pass

    # --- user32 ---
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int

    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL

    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL

    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT

    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC

    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    user32.EnumDisplayMonitors.restype = wintypes.BOOL

    user32.GetMonitorInfoW.argtypes = [
        wintypes.HMONITOR,
        ctypes.POINTER(MONITORINFOEXW),
    ]
    user32.GetMonitorInfoW.restype = wintypes.BOOL

    user32.EnumDisplaySettingsW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(DEVMODEW),
    ]
    user32.EnumDisplaySettingsW.restype = wintypes.BOOL

    user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    user32.AllowSetForegroundWindow.restype = wintypes.BOOL

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL

    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL

    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL

    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int

    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND

    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL

    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    user32.MoveWindow.argtypes = [
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.BOOL,
    ]
    user32.MoveWindow.restype = wintypes.BOOL

    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = wintypes.BOOL

    user32.AttachThreadInput.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.BOOL,
    ]
    user32.AttachThreadInput.restype = wintypes.BOOL

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL

    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL

    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE

    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL

    user32.CountClipboardFormats.argtypes = []
    user32.CountClipboardFormats.restype = ctypes.c_int

    # --- gdi32 ---
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC

    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP

    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ

    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    gdi32.BitBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    gdi32.BitBlt.restype = wintypes.BOOL

    gdi32.StretchBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    gdi32.StretchBlt.restype = wintypes.BOOL

    gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetStretchBltMode.restype = ctypes.c_int

    gdi32.SetBrushOrgEx.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(wintypes.POINT),
    ]
    gdi32.SetBrushOrgEx.restype = wintypes.BOOL

    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(BITMAPINFO),
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int

    # --- kernel32 ---
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL

    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p

    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    # --- 1ms timer resolution (reduces time.sleep jitter on Windows) ---
    try:
        winmm = ctypes.WinDLL("winmm")
        winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
        winmm.timeBeginPeriod.restype = wintypes.UINT
        winmm.timeEndPeriod.argtypes = [wintypes.UINT]
        winmm.timeEndPeriod.restype = wintypes.UINT
        winmm.timeBeginPeriod(1)
        atexit.register(winmm.timeEndPeriod, 1)
    except Exception:
        pass


_init_win32()


def _require_windows() -> None:
    if user32 is None or gdi32 is None or kernel32 is None:
        raise OSError("This operation requires Windows (win32).")


# ---------------------------------------------------------------------------
# Failsafe, Coordinates & Pure-Python PNG Encoder
# ---------------------------------------------------------------------------


def _is_failsafe_enabled() -> bool:
    return os.environ.get("PC_CONTROL_FAILSAFE", "1") != "0"


def get_cursor_pos() -> tuple[int, int]:
    """Return the current screen cursor position as (x, y)."""
    _require_windows()
    pt = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        err = ctypes.get_last_error()
        raise OSError(err, f"GetCursorPos failed (WinError {err})")
    return int(pt.x), int(pt.y)


def check_failsafe() -> None:
    """Abort input actions when failsafe is enabled and cursor is in (0..5, 0..5)."""
    if not _is_failsafe_enabled():
        return
    x, y = get_cursor_pos()
    if x <= 5 and y <= 5:
        raise FailsafeTriggeredError(
            f"Failsafe triggered: cursor at ({x}, {y}) is in the top-left corner. "
            "Move the mouse away from (0..5, 0..5) or set PC_CONTROL_FAILSAFE=0."
        )


def resolve_coords(x: float, y: float, coord_space: str = "screen") -> tuple[int, int]:
    """Resolve coordinates from 'screen' or 'normalized' (0..1000) into screen pixels."""
    if not (isinstance(x, (int, float)) and isinstance(y, (int, float))):
        raise ValueError("Coordinates x and y must be numbers.")
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError("Coordinates x and y must be finite numbers.")

    if coord_space == "screen":
        return int(round(x)), int(round(y))
    if coord_space == "normalized":
        _require_windows()
        cx = max(0.0, min(1000.0, float(x)))
        cy = max(0.0, min(1000.0, float(y)))
        width = user32.GetSystemMetrics(SM_CXSCREEN)
        height = user32.GetSystemMetrics(SM_CYSCREEN)
        px = int(round((cx / 1000.0) * max(width - 1, 0)))
        py = int(round((cy / 1000.0) * max(height - 1, 0)))
        return px, py
    raise ValueError(f"Unknown coord_space: {coord_space!r} (expected 'screen' or 'normalized').")


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_png_rgb(width: int, height: int, rgb_bytes: bytes | bytearray) -> bytes:
    """Encode raw 24-bit RGB pixels (row-major, top-to-bottom) as a PNG image."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid PNG dimensions: {width}x{height}")
    expected_len = width * height * 3
    if len(rgb_bytes) != expected_len:
        raise ValueError(
            f"rgb_bytes length mismatch: got {len(rgb_bytes)}, expected {expected_len}"
        )

    stride = width * 3
    raw = bytearray((stride + 1) * height)
    mv = memoryview(rgb_bytes)
    for row in range(height):
        dst_off = row * (stride + 1)
        src_off = row * stride
        raw[dst_off] = 0  # Filter type 0 (None)
        raw[dst_off + 1 : dst_off + 1 + stride] = mv[src_off : src_off + stride]

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), 1)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------------------
# Audit Logging
# ---------------------------------------------------------------------------


def _sanitize_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for key, value in args.items():
        if key == "text" and tool_name in ("keyboard_type", "set_clipboard", "ui_set_text"):
            sanitized[key] = {"text_length": len(value) if isinstance(value, str) else 0}
        elif key == "actions" and tool_name == "batch_actions" and isinstance(value, list):
            sanitized[key] = [
                {
                    "tool": item.get("tool"),
                    "args": _sanitize_args(str(item.get("tool", "")), item.get("args") or {})
                    if isinstance(item.get("args"), dict)
                    else {},
                }
                if isinstance(item, dict)
                else item
                for item in value
            ]
        elif isinstance(value, dict):
            sanitized[key] = {
                k: ({"text_length": len(v)} if k == "text" and isinstance(v, str) else v)
                for k, v in value.items()
            }
        else:
            sanitized[key] = value
    return sanitized


def _write_audit_log(
    tool_name: str,
    args: dict[str, Any],
    ok: bool,
    error: str | None = None,
) -> None:
    try:
        record: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tool": tool_name,
            "args": _sanitize_args(tool_name, args),
            "ok": ok,
        }
        if error is not None:
            record["error"] = error
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with AUDIT_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        # Never break tool execution or corrupt stdout due to audit log failures.
        pass


# ---------------------------------------------------------------------------
# Low-level Input Helpers
# ---------------------------------------------------------------------------


def _send_inputs(inputs: list[INPUT]) -> None:
    _require_windows()
    if not inputs:
        return
    arr_type = INPUT * len(inputs)
    arr = arr_type(*inputs)
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        err = ctypes.get_last_error()
        raise OSError(err, f"SendInput sent {sent}/{len(inputs)} events (WinError {err})")


def _make_mouse_input(flags: int, dx: int = 0, dy: int = 0, mouse_data: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = MOUSEINPUT(
        dx=dx,
        dy=dy,
        mouseData=ctypes.c_uint32(mouse_data).value,
        dwFlags=flags,
        time=0,
        dwExtraInfo=0,
    )
    return inp


def _make_vk_input(vk: int, key_up: bool = False) -> INPUT:
    flags = 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    if key_up:
        flags |= KEYEVENTF_KEYUP
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _make_unicode_input(code_unit: int, key_up: bool = False) -> INPUT:
    flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if key_up else 0)
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _resolve_vk(key: str) -> int:
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"Invalid key name: {key!r}")
    norm = key.strip().lower()
    if norm not in VK_MAP:
        raise ValueError(f"Unknown key name: {key!r}")
    return VK_MAP[norm]


def _set_cursor_pos(x: int, y: int) -> None:
    _require_windows()
    if not user32.SetCursorPos(int(x), int(y)):
        err = ctypes.get_last_error()
        raise OSError(err, f"SetCursorPos({x}, {y}) failed (WinError {err})")


def _button_flags(button: str) -> tuple[int, int]:
    btn = button.lower()
    if btn == "left":
        return MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
    if btn == "right":
        return MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    if btn == "middle":
        return MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    raise ValueError(f"Unknown mouse button: {button!r} (expected 'left', 'right', or 'middle').")


# ---------------------------------------------------------------------------
# Window Helpers
# ---------------------------------------------------------------------------


def _get_window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _get_process_name(pid: int) -> str | None:
    if pid <= 0:
        return None
    if psutil is not None:
        try:
            return psutil.Process(pid).name()
        except Exception:
            pass
    try:
        proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not proc:
            return None
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
                return Path(buf.value).name
        finally:
            kernel32.CloseHandle(proc)
    except Exception:
        return None
    return None


def _enum_windows_info(
    include_minimized: bool = True,
    filter_title: str | None = None,
) -> list[dict[str, Any]]:
    _require_windows()
    fg_hwnd = user32.GetForegroundWindow() or 0
    needle = filter_title.lower() if filter_title else None
    results: list[dict[str, Any]] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        title = _get_window_title(hwnd)
        if not title:
            return True
        if needle is not None and needle not in title.lower():
            return True
        is_min = bool(user32.IsIconic(hwnd))
        if not include_minimized and is_min:
            return True
        is_max = bool(user32.IsZoomed(hwnd))
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        results.append(
            {
                "hwnd": int(hwnd),
                "title": title,
                "pid": int(pid.value),
                "process_name": _get_process_name(int(pid.value)),
                "rect": {
                    "x": int(rect.left),
                    "y": int(rect.top),
                    "width": int(rect.right - rect.left),
                    "height": int(rect.bottom - rect.top),
                },
                "is_minimized": is_min,
                "is_maximized": is_max,
                "is_foreground": int(hwnd) == int(fg_hwnd),
            }
        )
        return True

    cb = WNDENUMPROC(_callback)
    user32.EnumWindows(cb, 0)
    return results


def _resolve_target_window(hwnd: int | None = None, title: str | None = None) -> dict[str, Any]:
    _require_windows()
    if hwnd is not None:
        hwnd_int = int(hwnd)
        if not user32.IsWindow(hwnd_int):
            raise ValueError(f"Window handle {hwnd_int} is not a valid window.")
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd_int, ctypes.byref(rect))
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd_int, ctypes.byref(pid))
        return {
            "hwnd": hwnd_int,
            "title": _get_window_title(hwnd_int),
            "pid": int(pid.value),
            "process_name": _get_process_name(int(pid.value)),
            "rect": {
                "x": int(rect.left),
                "y": int(rect.top),
                "width": int(rect.right - rect.left),
                "height": int(rect.bottom - rect.top),
            },
            "is_minimized": bool(user32.IsIconic(hwnd_int)),
            "is_maximized": bool(user32.IsZoomed(hwnd_int)),
            "is_foreground": hwnd_int == int(user32.GetForegroundWindow() or 0),
        }
    if title:
        matches = _enum_windows_info(include_minimized=True, filter_title=title)
        if not matches:
            raise ValueError(f"No visible window found matching title substring {title!r}.")
        return matches[0]
    raise ValueError("Provide either 'hwnd' or 'title' to identify the target window.")


def _get_monitors_info() -> list[dict[str, Any]]:
    """Enumerate connected display monitors with work area and refresh rate."""
    _require_windows()
    raw_monitors: list[dict[str, Any]] = []

    def _callback(
        hmonitor: Any,
        _hdc: Any,
        _lprc: Any,
        _lparam: int,
    ) -> bool:
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi)):
            return True
        device = str(mi.szDevice)
        refresh_hz = 0
        try:
            dm = DEVMODEW()
            dm.dmSize = ctypes.sizeof(DEVMODEW)
            if user32.EnumDisplaySettingsW(
                device, ENUM_CURRENT_SETTINGS, ctypes.byref(dm)
            ):
                refresh_hz = int(dm.dmDisplayFrequency)
        except Exception:
            refresh_hz = 0
        rm = mi.rcMonitor
        rw = mi.rcWork
        raw_monitors.append(
            {
                "device": device,
                "is_primary": bool(mi.dwFlags & MONITORINFOF_PRIMARY),
                "rect": {
                    "x": int(rm.left),
                    "y": int(rm.top),
                    "width": int(rm.right - rm.left),
                    "height": int(rm.bottom - rm.top),
                },
                "work_area": {
                    "x": int(rw.left),
                    "y": int(rw.top),
                    "width": int(rw.right - rw.left),
                    "height": int(rw.bottom - rw.top),
                },
                "refresh_rate_hz": refresh_hz,
            }
        )
        return True

    cb = MONITORENUMPROC(_callback)
    user32.EnumDisplayMonitors(None, None, cb, 0)
    raw_monitors.sort(
        key=lambda m: (not m["is_primary"], m["rect"]["x"], m["rect"]["y"])
    )
    monitors: list[dict[str, Any]] = []
    for idx, m in enumerate(raw_monitors, start=1):
        monitors.append({"index": idx, **m})
    return monitors


def _compute_snap_rect(
    work_area: dict[str, int],
    action: str,
    cur_w: int = 1000,
    cur_h: int = 700,
) -> tuple[int, int, int, int]:
    """Compute (x, y, width, height) for window snap/center actions inside work_area."""
    wa_x = int(work_area["x"])
    wa_y = int(work_area["y"])
    wa_w = int(work_area["width"])
    wa_h = int(work_area["height"])
    half_w = wa_w // 2
    half_h = wa_h // 2

    if action == "snap_left":
        return (wa_x, wa_y, half_w, wa_h)
    if action == "snap_right":
        return (wa_x + half_w, wa_y, wa_w - half_w, wa_h)
    if action == "snap_top_left":
        return (wa_x, wa_y, half_w, half_h)
    if action == "snap_top_right":
        return (wa_x + half_w, wa_y, wa_w - half_w, half_h)
    if action == "snap_bottom_left":
        return (wa_x, wa_y + half_h, half_w, wa_h - half_h)
    if action == "snap_bottom_right":
        return (wa_x + half_w, wa_y + half_h, wa_w - half_w, wa_h - half_h)
    if action == "center":
        w = min(max(1, int(cur_w)), wa_w)
        h = min(max(1, int(cur_h)), wa_h)
        return (wa_x + (wa_w - w) // 2, wa_y + (wa_h - h) // 2, w, h)
    raise ValueError(f"Unsupported snap action: {action!r}")


def _get_window_monitor(
    rect: dict[str, int],
    monitors: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not monitors:
        return None
    cx = int(rect["x"]) + int(rect["width"]) // 2
    cy = int(rect["y"]) + int(rect["height"]) // 2
    for m in monitors:
        r = m["rect"]
        if r["x"] <= cx < r["x"] + r["width"] and r["y"] <= cy < r["y"] + r["height"]:
            return m
    for m in monitors:
        if m.get("is_primary"):
            return m
    return monitors[0]


def _select_target_monitor(
    monitors: list[dict[str, Any]],
    monitor_arg: int | None,
    current_mon: dict[str, Any] | None,
    cycle: bool = False,
) -> dict[str, Any]:
    if not monitors:
        raise RuntimeError("No display monitors detected.")
    if monitor_arg is not None:
        idx = int(monitor_arg)
        if idx == 0:
            for m in monitors:
                if m.get("is_primary"):
                    return m
            return monitors[0]
        if 1 <= idx <= len(monitors):
            return monitors[idx - 1]
        raise ValueError(
            f"Monitor index {idx} out of range (0 for primary, or 1..{len(monitors)})."
        )
    if cycle and current_mon is not None:
        for i, m in enumerate(monitors):
            if m["index"] == current_mon["index"]:
                return monitors[(i + 1) % len(monitors)]
    return current_mon or monitors[0]


def _wait_window_restored(hwnd: int, timeout: float = 0.2) -> None:
    deadline = time.perf_counter() + max(0.0, timeout)
    while user32.IsIconic(hwnd) and time.perf_counter() < deadline:
        time.sleep(0.01)


def _focus_hwnd(hwnd: int) -> bool:
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    try:
        user32.AllowSetForegroundWindow(ASFW_ANY)
    except Exception:
        pass
    user32.SetForegroundWindow(hwnd)
    if int(user32.GetForegroundWindow() or 0) == hwnd:
        return True

    # AttachThreadInput fallback when Windows blocks background focus stealing
    cur_tid = int(kernel32.GetCurrentThreadId())
    fg_hwnd = user32.GetForegroundWindow()
    fg_tid = int(user32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
    target_tid = int(user32.GetWindowThreadProcessId(hwnd, None))

    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid and target_tid != fg_tid:
            attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
        user32.BringWindowToTop(hwnd)
        user32.ShowWindow(hwnd, SW_SHOW)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached_target:
            user32.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)

    if int(user32.GetForegroundWindow() or 0) == hwnd:
        return True

    # Single harmless Alt (VK_MENU) tap fallback to satisfy Windows foreground lock
    try:
        alt_vk = VK_MAP["alt"]
        _send_inputs([_make_vk_input(alt_vk, False), _make_vk_input(alt_vk, True)])
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass

    return int(user32.GetForegroundWindow() or 0) == hwnd


# ---------------------------------------------------------------------------
# Screenshot Capture (Native GDI+ JPEG + Fast PNG Fallback)
# ---------------------------------------------------------------------------

_GDIPLUS_STATE: dict[str, Any] = {"initialized": False, "available": False}


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _GdiplusStartupInput(ctypes.Structure):
    _fields_ = [
        ("GdiplusVersion", wintypes.UINT),
        ("DebugEventCallback", ctypes.c_void_p),
        ("SuppressBackgroundThread", wintypes.BOOL),
        ("SuppressExternalCodecs", wintypes.BOOL),
    ]


class _EncoderParameter(ctypes.Structure):
    _fields_ = [
        ("Guid", _GUID),
        ("NumberOfValues", wintypes.ULONG),
        ("Type", wintypes.ULONG),
        ("Value", ctypes.c_void_p),
    ]


class _EncoderParameters(ctypes.Structure):
    _fields_ = [
        ("Count", wintypes.UINT),
        ("Parameter", _EncoderParameter * 1),
    ]


_CLSID_JPEG = _GUID(
    0x557CF401,
    0x1A04,
    0x11D3,
    (ctypes.c_ubyte * 8)(0x9A, 0x73, 0x00, 0x00, 0xF8, 0x1E, 0xF3, 0x2E),
)
_ENCODER_QUALITY_GUID = _GUID(
    0x1D5BE4B5,
    0xFA4A,
    0x452D,
    (ctypes.c_ubyte * 8)(0x9C, 0xDD, 0x5D, 0xB3, 0x51, 0x05, 0xE7, 0xEB),
)


def _ensure_gdiplus() -> bool:
    if _GDIPLUS_STATE["initialized"]:
        return bool(_GDIPLUS_STATE["available"])
    _GDIPLUS_STATE["initialized"] = True
    try:
        gdiplus = ctypes.WinDLL("gdiplus", use_last_error=True)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)

        gdiplus.GdiplusStartup.argtypes = [
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.POINTER(_GdiplusStartupInput),
            ctypes.c_void_p,
        ]
        gdiplus.GdiplusStartup.restype = ctypes.c_int

        gdiplus.GdipCreateBitmapFromHBITMAP.argtypes = [
            wintypes.HBITMAP,
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        gdiplus.GdipCreateBitmapFromHBITMAP.restype = ctypes.c_int

        gdiplus.GdipSaveImageToStream.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
        ]
        gdiplus.GdipSaveImageToStream.restype = ctypes.c_int

        gdiplus.GdipDisposeImage.argtypes = [ctypes.c_void_p]
        gdiplus.GdipDisposeImage.restype = ctypes.c_int

        ole32.CreateStreamOnHGlobal.argtypes = [
            wintypes.HGLOBAL,
            wintypes.BOOL,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CreateStreamOnHGlobal.restype = ctypes.c_long

        ole32.GetHGlobalFromStream.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.HGLOBAL),
        ]
        ole32.GetHGlobalFromStream.restype = ctypes.c_long

        kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalSize.restype = ctypes.c_size_t

        token = ctypes.c_size_t(0)
        startup = _GdiplusStartupInput(1, None, False, False)
        if gdiplus.GdiplusStartup(ctypes.byref(token), ctypes.byref(startup), None) == 0:
            _GDIPLUS_STATE["gdiplus"] = gdiplus
            _GDIPLUS_STATE["ole32"] = ole32
            _GDIPLUS_STATE["token"] = token
            _GDIPLUS_STATE["available"] = True
            return True
    except Exception:
        pass
    _GDIPLUS_STATE["available"] = False
    return False


def _encode_hbitmap_jpeg(hbitmap: int, quality: int = 70) -> bytes | None:
    if not _ensure_gdiplus():
        return None
    gdiplus = _GDIPLUS_STATE["gdiplus"]
    ole32 = _GDIPLUS_STATE["ole32"]
    q_val = wintypes.ULONG(max(10, min(95, int(quality))))

    img = ctypes.c_void_p(0)
    stream = ctypes.c_void_p(0)
    try:
        if gdiplus.GdipCreateBitmapFromHBITMAP(hbitmap, None, ctypes.byref(img)) != 0:
            return None
        if ole32.CreateStreamOnHGlobal(None, True, ctypes.byref(stream)) != 0:
            return None
        ep = _EncoderParameters()
        ep.Count = 1
        ep.Parameter[0].Guid = _ENCODER_QUALITY_GUID
        ep.Parameter[0].NumberOfValues = 1
        ep.Parameter[0].Type = 4  # EncoderParameterValueTypeLong
        ep.Parameter[0].Value = ctypes.addressof(q_val)

        if (
            gdiplus.GdipSaveImageToStream(
                img, stream, ctypes.byref(_CLSID_JPEG), ctypes.byref(ep)
            )
            != 0
        ):
            return None
        hglob = wintypes.HGLOBAL(0)
        if ole32.GetHGlobalFromStream(stream, ctypes.byref(hglob)) != 0:
            return None
        size = int(kernel32.GlobalSize(hglob))
        if size <= 0:
            return None
        ptr = kernel32.GlobalLock(hglob)
        if not ptr:
            return None
        try:
            return ctypes.string_at(ptr, size)
        finally:
            kernel32.GlobalUnlock(hglob)
    finally:
        if stream.value:
            try:
                vtable = ctypes.cast(
                    ctypes.cast(stream, ctypes.POINTER(ctypes.c_void_p))[0],
                    ctypes.POINTER(ctypes.c_void_p),
                )
                ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])(stream)
            except Exception:
                pass
        if img.value:
            gdiplus.GdipDisposeImage(img)


def capture_screen(
    mode: str = "primary",
    region: dict[str, Any] | None = None,
    max_width: int = 896,
    image_format: str = "jpeg",
    quality: int = 65,
    hwnd: int | None = None,
    title: str | None = None,
    fast: bool = True,
) -> tuple[bytes, dict[str, Any], int, int, str]:
    """Capture screen via Win32 GDI and encode as JPEG (fast default) or PNG.

    Returns (image_bytes, captured_rect, out_width, out_height, mime_type).
    """
    _require_windows()
    fmt = str(image_format or "jpeg").lower()
    if fmt not in ("jpeg", "jpg", "png"):
        raise ValueError(f"Unknown screenshot format: {image_format!r} (expected 'jpeg' or 'png').")

    if mode == "primary":
        cap_x = 0
        cap_y = 0
        cap_w = int(user32.GetSystemMetrics(SM_CXSCREEN))
        cap_h = int(user32.GetSystemMetrics(SM_CYSCREEN))
    elif mode == "all":
        cap_x = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        cap_y = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        cap_w = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        cap_h = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    elif mode == "window":
        if hwnd is None and not title:
            fg = int(user32.GetForegroundWindow() or 0)
            if not fg:
                raise ValueError("No foreground window found for mode='window'.")
            target = _resolve_target_window(hwnd=fg)
        else:
            target = _resolve_target_window(hwnd=hwnd, title=title)
        r = target["rect"]
        cap_x = int(r["x"])
        cap_y = int(r["y"])
        cap_w = int(r["width"])
        cap_h = int(r["height"])
    elif mode == "region":
        if not isinstance(region, dict):
            raise ValueError("region object {x, y, width, height} is required when mode='region'.")
        cap_x = int(region["x"])
        cap_y = int(region["y"])
        cap_w = int(region["width"])
        cap_h = int(region["height"])
    else:
        raise ValueError(
            f"Unknown screenshot mode: {mode!r} (expected 'primary', 'all', 'window', or 'region')."
        )

    if cap_w <= 0 or cap_h <= 0:
        raise ValueError(f"Capture dimensions must be positive, got {cap_w}x{cap_h}.")

    if max_width is not None and int(max_width) > 0 and int(max_width) < cap_w:
        out_w = int(max_width)
        out_h = max(1, int(round(cap_h * (out_w / cap_w))))
        need_resize = True
    else:
        out_w = cap_w
        out_h = cap_h
        need_resize = False

    src_dc = None
    cap_dc = None
    cap_bmp = None
    cap_old = None
    out_dc = None
    out_bmp = None
    out_old = None
    try:
        src_dc = user32.GetDC(None)
        if not src_dc:
            raise OSError(ctypes.get_last_error(), "GetDC(NULL) failed")

        cap_dc = gdi32.CreateCompatibleDC(src_dc)
        if not cap_dc:
            raise OSError(ctypes.get_last_error(), "CreateCompatibleDC failed")

        cap_bmp = gdi32.CreateCompatibleBitmap(src_dc, cap_w, cap_h)
        if not cap_bmp:
            raise OSError(ctypes.get_last_error(), "CreateCompatibleBitmap failed")

        cap_old = gdi32.SelectObject(cap_dc, cap_bmp)
        if not gdi32.BitBlt(cap_dc, 0, 0, cap_w, cap_h, src_dc, cap_x, cap_y, SRCCOPY | CAPTUREBLT):
            # Fallback without CAPTUREBLT if driver rejects it
            if not gdi32.BitBlt(cap_dc, 0, 0, cap_w, cap_h, src_dc, cap_x, cap_y, SRCCOPY):
                err = ctypes.get_last_error()
                raise OSError(err, f"BitBlt failed (WinError {err})")

        target_dc = cap_dc
        target_bmp = cap_bmp
        if need_resize:
            out_dc = gdi32.CreateCompatibleDC(src_dc)
            if not out_dc:
                raise OSError(ctypes.get_last_error(), "CreateCompatibleDC (resize) failed")
            out_bmp = gdi32.CreateCompatibleBitmap(src_dc, out_w, out_h)
            if not out_bmp:
                raise OSError(ctypes.get_last_error(), "CreateCompatibleBitmap (resize) failed")
            out_old = gdi32.SelectObject(out_dc, out_bmp)
            if fast:
                gdi32.SetStretchBltMode(out_dc, COLORONCOLOR)
            else:
                gdi32.SetStretchBltMode(out_dc, HALFTONE)
                gdi32.SetBrushOrgEx(out_dc, 0, 0, None)
            if not gdi32.StretchBlt(
                out_dc, 0, 0, out_w, out_h, cap_dc, 0, 0, cap_w, cap_h, SRCCOPY
            ):
                err = ctypes.get_last_error()
                raise OSError(err, f"StretchBlt failed (WinError {err})")
            target_dc = out_dc
            target_bmp = out_bmp

        captured_rect = {"x": cap_x, "y": cap_y, "width": cap_w, "height": cap_h}

        if fmt in ("jpeg", "jpg"):
            # Deselect target bitmap from DC before handing HBITMAP to GDI+
            if need_resize and out_old is not None:
                gdi32.SelectObject(out_dc, out_old)
                out_old = None
            elif not need_resize and cap_old is not None:
                gdi32.SelectObject(cap_dc, cap_old)
                cap_old = None

            jpeg_bytes = _encode_hbitmap_jpeg(target_bmp, quality=quality)
            if jpeg_bytes is not None:
                return jpeg_bytes, captured_rect, out_w, out_h, "image/jpeg"

            # Re-select if GDI+ unexpectedly failed and we fall back to PNG
            if need_resize:
                out_old = gdi32.SelectObject(out_dc, out_bmp)
            else:
                cap_old = gdi32.SelectObject(cap_dc, cap_bmp)

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = out_w
        bmi.bmiHeader.biHeight = -out_h  # Negative for top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bmi.bmiHeader.biSizeImage = out_w * out_h * 4

        buf_size = out_w * out_h * 4
        bgra_buf = (ctypes.c_ubyte * buf_size)()
        lines = gdi32.GetDIBits(
            target_dc,
            target_bmp,
            0,
            out_h,
            bgra_buf,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
        )
        if lines != out_h:
            err = ctypes.get_last_error()
            raise OSError(err, f"GetDIBits returned {lines}/{out_h} scanlines (WinError {err})")

        bgra = memoryview(bgra_buf)
        rgb = bytearray(out_w * out_h * 3)
        rgb[0::3] = bgra[2::4]
        rgb[1::3] = bgra[1::4]
        rgb[2::3] = bgra[0::4]

        png_bytes = encode_png_rgb(out_w, out_h, rgb)
        return png_bytes, captured_rect, out_w, out_h, "image/png"
    finally:
        if out_dc is not None:
            if out_old is not None:
                gdi32.SelectObject(out_dc, out_old)
            gdi32.DeleteDC(out_dc)
        if out_bmp is not None:
            gdi32.DeleteObject(out_bmp)
        if cap_dc is not None:
            if cap_old is not None:
                gdi32.SelectObject(cap_dc, cap_old)
            gdi32.DeleteDC(cap_dc)
        if cap_bmp is not None:
            gdi32.DeleteObject(cap_bmp)
        if src_dc is not None:
            user32.ReleaseDC(None, src_dc)


# ---------------------------------------------------------------------------
# Clipboard Helpers
# ---------------------------------------------------------------------------


def _open_clipboard_with_retry(attempts: int = 5, delay: float = 0.05) -> None:
    for i in range(attempts):
        if user32.OpenClipboard(None):
            return
        if i < attempts - 1:
            time.sleep(delay)
    err = ctypes.get_last_error()
    raise OSError(err, f"OpenClipboard failed after {attempts} attempts (WinError {err})")


# ---------------------------------------------------------------------------
# Tool Implementations (24 tools)
# ---------------------------------------------------------------------------


def _json_text_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ]
    }


def tool_get_screen_info(args: dict[str, Any]) -> dict[str, Any]:
    _require_windows()
    include_processes = bool(args.get("include_processes", False)) if isinstance(args, dict) else False
    primary_w = int(user32.GetSystemMetrics(SM_CXSCREEN))
    primary_h = int(user32.GetSystemMetrics(SM_CYSCREEN))
    virt_x = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    virt_y = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    virt_w = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    virt_h = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    cx, cy = get_cursor_pos()
    fg_hwnd = int(user32.GetForegroundWindow() or 0)
    fg_title = _get_window_title(fg_hwnd) if fg_hwnd else ""

    info: dict[str, Any] = {
        "primary_screen": {"width": primary_w, "height": primary_h},
        "virtual_screen": {"x": virt_x, "y": virt_y, "width": virt_w, "height": virt_h},
        "monitors": _get_monitors_info(),
        "cursor": {"x": cx, "y": cy},
        "foreground_window": {"hwnd": fg_hwnd, "title": fg_title},
        "failsafe_enabled": _is_failsafe_enabled(),
    }

    if psutil is not None:
        try:
            sys_info: dict[str, Any] = {
                "cpu_percent": psutil.cpu_percent(interval=None),
                "memory_percent": psutil.virtual_memory().percent,
            }
            batt = psutil.sensors_battery()
            if batt is not None:
                sys_info["battery"] = {
                    "percent": batt.percent,
                    "power_plugged": batt.power_plugged,
                    "secsleft": batt.secsleft,
                }
            else:
                sys_info["battery"] = None
            info["system"] = sys_info
        except Exception:
            pass

        if include_processes:
            procs: list[dict[str, Any]] = []
            try:
                for p in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent"]):
                    try:
                        pinfo = p.info
                        mem = pinfo.get("memory_info")
                        rss_mb = round((mem.rss / (1024 * 1024)), 1) if mem else 0.0
                        cpu = pinfo.get("cpu_percent")
                        procs.append(
                            {
                                "pid": int(pinfo.get("pid") or 0),
                                "name": str(pinfo.get("name") or ""),
                                "memory_mb": float(rss_mb),
                                "cpu_percent": float(round(cpu, 1)) if cpu is not None else 0.0,
                            }
                        )
                    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                        continue
                    except Exception:
                        continue
                procs.sort(key=lambda item: item["memory_mb"], reverse=True)
                info["top_processes"] = procs[:8]
            except Exception:
                info["top_processes"] = []

            disks: list[dict[str, Any]] = []
            try:
                for part in psutil.disk_partitions(all=False):
                    opts = (part.opts or "").lower()
                    if "cdrom" in opts or not part.fstype:
                        continue
                    if opts and "fixed" not in opts:
                        continue
                    try:
                        usage = psutil.disk_usage(part.mountpoint)
                        disks.append(
                            {
                                "mountpoint": part.mountpoint,
                                "free_gb": round(usage.free / (1024 ** 3), 2),
                                "total_gb": round(usage.total / (1024 ** 3), 2),
                                "percent": round(float(usage.percent), 1),
                            }
                        )
                    except Exception:
                        continue
                info["disks"] = disks
            except Exception:
                info["disks"] = []

    return _json_text_result(info)


def tool_take_screenshot(args: dict[str, Any]) -> dict[str, Any]:
    mode = str(args.get("mode", "primary"))
    region = args.get("region")
    max_width = int(args.get("max_width", 896))
    image_format = str(args.get("format", "jpeg"))
    quality = int(args.get("quality", 65))
    fast = bool(args.get("fast", True))
    save_path = args.get("save_path")
    hwnd = args.get("hwnd")
    title = args.get("title")

    img_bytes, captured_rect, out_w, out_h, mime_type = capture_screen(
        mode=mode,
        region=region,
        max_width=max_width,
        image_format=image_format,
        quality=quality,
        hwnd=int(hwnd) if hwnd is not None else None,
        title=str(title) if title is not None else None,
        fast=fast,
    )

    meta: dict[str, Any] = {
        "mode": mode,
        "captured_rect": captured_rect,
        "width": out_w,
        "height": out_h,
        "format": "jpeg" if mime_type == "image/jpeg" else "png",
        "size_bytes": len(img_bytes),
    }

    if save_path:
        dest = Path(str(save_path)).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(img_bytes)
        meta["saved_to"] = str(dest)

    b64 = base64.b64encode(img_bytes).decode("ascii")
    return {
        "content": [
            {"type": "text", "text": json.dumps(meta, ensure_ascii=False)},
            {"type": "image", "data": b64, "mimeType": mime_type},
        ]
    }


def tool_mouse_move(args: dict[str, Any]) -> dict[str, Any]:
    if "x" not in args or "y" not in args:
        raise ValueError("mouse_move requires both 'x' and 'y'.")
    coord_space = str(args.get("coord_space", "screen"))
    check_failsafe()
    px, py = resolve_coords(args["x"], args["y"], coord_space)
    _set_cursor_pos(px, py)
    return _json_text_result({"ok": True, "x": px, "y": py, "coord_space": coord_space})


def tool_mouse_click(args: dict[str, Any]) -> dict[str, Any]:
    button = str(args.get("button", "left"))
    clicks = int(args.get("clicks", 1))
    if clicks not in (1, 2):
        raise ValueError(f"clicks must be 1 or 2, got {clicks}.")
    down_flag, up_flag = _button_flags(button)

    coord_space = str(args.get("coord_space", "screen"))
    has_x = args.get("x") is not None
    has_y = args.get("y") is not None
    if has_x != has_y:
        raise ValueError("Provide both 'x' and 'y', or omit both to click at current cursor.")

    check_failsafe()
    if has_x and has_y:
        px, py = resolve_coords(args["x"], args["y"], coord_space)
        _set_cursor_pos(px, py)
        time.sleep(0.002)
    else:
        px, py = get_cursor_pos()

    for i in range(clicks):
        _send_inputs([_make_mouse_input(down_flag), _make_mouse_input(up_flag)])
        if i < clicks - 1:
            time.sleep(0.05)

    return _json_text_result(
        {"ok": True, "x": px, "y": py, "button": button.lower(), "clicks": clicks}
    )


def tool_mouse_drag(args: dict[str, Any]) -> dict[str, Any]:
    for key in ("start_x", "start_y", "end_x", "end_y"):
        if key not in args:
            raise ValueError(f"mouse_drag requires '{key}'.")
    coord_space = str(args.get("coord_space", "screen"))
    button = str(args.get("button", "left"))
    duration_ms = max(0, min(10000, int(args.get("duration_ms", 300))))
    steps = max(1, min(200, int(args.get("steps", 20))))
    down_flag, up_flag = _button_flags(button)

    sx, sy = resolve_coords(args["start_x"], args["start_y"], coord_space)
    ex, ey = resolve_coords(args["end_x"], args["end_y"], coord_space)

    check_failsafe()
    _set_cursor_pos(sx, sy)
    time.sleep(0.02)

    step_delay = (duration_ms / 1000.0) / steps if duration_ms > 0 else 0.0
    _send_inputs([_make_mouse_input(down_flag)])
    try:
        for i in range(1, steps + 1):
            check_failsafe()
            t = i / steps
            nx = int(round(sx + (ex - sx) * t))
            ny = int(round(sy + (ey - sy) * t))
            _set_cursor_pos(nx, ny)
            if step_delay > 0:
                time.sleep(step_delay)
    finally:
        _send_inputs([_make_mouse_input(up_flag)])

    return _json_text_result(
        {
            "ok": True,
            "start": {"x": sx, "y": sy},
            "end": {"x": ex, "y": ey},
            "button": button.lower(),
            "duration_ms": duration_ms,
            "steps": steps,
        }
    )


def tool_mouse_scroll(args: dict[str, Any]) -> dict[str, Any]:
    if "delta" not in args:
        raise ValueError("mouse_scroll requires 'delta'.")
    delta = float(args["delta"])
    if not math.isfinite(delta):
        raise ValueError("delta must be a finite number.")
    direction = str(args.get("direction", "vertical")).lower()
    if direction == "vertical":
        flag = MOUSEEVENTF_WHEEL
    elif direction == "horizontal":
        flag = MOUSEEVENTF_HWHEEL
    else:
        raise ValueError(f"Unknown direction: {direction!r} (expected 'vertical' or 'horizontal').")

    coord_space = str(args.get("coord_space", "screen"))
    has_x = args.get("x") is not None
    has_y = args.get("y") is not None
    if has_x != has_y:
        raise ValueError("Provide both 'x' and 'y', or omit both to scroll at current cursor.")

    check_failsafe()
    if has_x and has_y:
        px, py = resolve_coords(args["x"], args["y"], coord_space)
        _set_cursor_pos(px, py)
        time.sleep(0.002)
    else:
        px, py = get_cursor_pos()

    mouse_data = ctypes.c_uint32(int(round(delta * 120))).value
    _send_inputs([_make_mouse_input(flag, mouse_data=mouse_data)])

    return _json_text_result(
        {
            "ok": True,
            "x": px,
            "y": py,
            "delta": delta,
            "direction": direction,
        }
    )


def _clipboard_write_unicode(text: str) -> None:
    data = text.encode("utf-16-le") + b"\x00\x00"
    _open_clipboard_with_retry()
    hmem = None
    ownership_transferred = False
    try:
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not hmem:
            err = ctypes.get_last_error()
            raise OSError(err, f"GlobalAlloc failed (WinError {err})")
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            err = ctypes.get_last_error()
            raise OSError(err, f"GlobalLock failed (WinError {err})")
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.EmptyClipboard():
            err = ctypes.get_last_error()
            raise OSError(err, f"EmptyClipboard failed (WinError {err})")
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            err = ctypes.get_last_error()
            raise OSError(err, f"SetClipboardData failed (WinError {err})")
        ownership_transferred = True
    finally:
        if hmem and not ownership_transferred:
            kernel32.GlobalFree(hmem)
        user32.CloseClipboard()


def _clipboard_clear() -> None:
    _open_clipboard_with_retry()
    try:
        user32.EmptyClipboard()
    finally:
        user32.CloseClipboard()


def _paste_text_preserving_clipboard(text: str, force: bool = False) -> bool:
    """Paste text via Ctrl+V while backing up and restoring text/empty clipboards.

    Returns False without modifying the clipboard when ``force`` is False and the
    clipboard currently holds non-text data (such as an image or file list).
    """
    _require_windows()
    saved_text: str | None = None
    was_empty = False
    try:
        _open_clipboard_with_retry()
        try:
            if user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if handle:
                    ptr = kernel32.GlobalLock(handle)
                    if ptr:
                        try:
                            byte_size = int(kernel32.GlobalSize(handle))
                            if byte_size > 0:
                                raw = ctypes.wstring_at(ptr, byte_size // 2)
                                saved_text = raw.split("\x00", 1)[0]
                            else:
                                saved_text = ctypes.wstring_at(ptr)
                        finally:
                            kernel32.GlobalUnlock(handle)
                else:
                    was_empty = True
            elif int(user32.CountClipboardFormats()) == 0:
                was_empty = True
            elif not force:
                return False
        finally:
            user32.CloseClipboard()
    except OSError:
        if not force:
            return False

    _clipboard_write_unicode(text)
    try:
        check_failsafe()
        ctrl_vk = VK_MAP["ctrl"]
        v_vk = VK_MAP["v"]
        _send_inputs(
            [
                _make_vk_input(ctrl_vk, False),
                _make_vk_input(v_vk, False),
                _make_vk_input(v_vk, True),
                _make_vk_input(ctrl_vk, True),
            ]
        )
        time.sleep(0.08)
    finally:
        try:
            if saved_text is not None:
                _clipboard_write_unicode(saved_text)
            elif was_empty:
                _clipboard_clear()
        except Exception:
            pass
    return True


def _build_char_events(ch: str) -> list[INPUT]:
    if ch == "\n":
        vk = VK_MAP["enter"]
        return [_make_vk_input(vk, False), _make_vk_input(vk, True)]
    if ch == "\t":
        vk = VK_MAP["tab"]
        return [_make_vk_input(vk, False), _make_vk_input(vk, True)]
    raw = ch.encode("utf-16-le")
    events: list[INPUT] = []
    for offset in range(0, len(raw), 2):
        (code_unit,) = struct.unpack("<H", raw[offset : offset + 2])
        events.append(_make_unicode_input(code_unit, False))
        events.append(_make_unicode_input(code_unit, True))
    return events


def tool_keyboard_type(args: dict[str, Any]) -> dict[str, Any]:
    if "text" not in args or not isinstance(args["text"], str):
        raise ValueError("keyboard_type requires a string 'text' argument.")
    text = args["text"]
    interval_ms = max(0, min(200, int(args.get("interval_ms", 0))))
    method = str(args.get("method", "auto")).strip().lower()
    if method not in ("auto", "unicode", "paste"):
        raise ValueError(
            f"Unknown keyboard_type method: {method!r} (expected 'auto', 'unicode', or 'paste')."
        )
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")

    check_failsafe()
    should_paste = method == "paste" or (
        method == "auto"
        and interval_ms == 0
        and (len(normalized) > 40 or "\n" in normalized)
    )
    if should_paste and _paste_text_preserving_clipboard(
        normalized, force=(method == "paste")
    ):
        return _json_text_result(
            {
                "ok": True,
                "text_length": len(text),
                "interval_ms": interval_ms,
                "method": "paste",
            }
        )

    if interval_ms == 0:
        if len(normalized) > 16:
            chunk_size = 16
            for start in range(0, len(normalized), chunk_size):
                check_failsafe()
                events: list[INPUT] = []
                for ch in normalized[start : start + chunk_size]:
                    events.extend(_build_char_events(ch))
                if events:
                    _send_inputs(events)
                if start + chunk_size < len(normalized):
                    time.sleep(0.005)
        else:
            events = []
            for ch in normalized:
                events.extend(_build_char_events(ch))
            if events:
                _send_inputs(events)
    else:
        delay = interval_ms / 1000.0
        total = len(normalized)
        for idx, ch in enumerate(normalized):
            check_failsafe()
            _send_inputs(_build_char_events(ch))
            if delay > 0 and idx < total - 1:
                time.sleep(delay)

    return _json_text_result(
        {
            "ok": True,
            "text_length": len(text),
            "interval_ms": interval_ms,
            "method": "unicode",
        }
    )


def tool_keyboard_press(args: dict[str, Any]) -> dict[str, Any]:
    if "key" not in args:
        raise ValueError("keyboard_press requires 'key'.")
    key = str(args["key"])
    vk = _resolve_vk(key)
    count = max(1, min(50, int(args.get("count", 1))))

    check_failsafe()
    for i in range(count):
        _send_inputs([_make_vk_input(vk, False), _make_vk_input(vk, True)])
        if i < count - 1:
            time.sleep(0.02)

    return _json_text_result({"ok": True, "key": key.strip().lower(), "count": count})


def tool_keyboard_hotkey(args: dict[str, Any]) -> dict[str, Any]:
    keys = args.get("keys")
    if not isinstance(keys, list) or not (1 <= len(keys) <= 6):
        raise ValueError("keyboard_hotkey requires 'keys' as an array of 1 to 6 key names.")
    vks = [_resolve_vk(str(k)) for k in keys]

    check_failsafe()
    pressed: list[int] = []
    try:
        for vk in vks:
            _send_inputs([_make_vk_input(vk, False)])
            pressed.append(vk)
            time.sleep(0.01)
        time.sleep(0.02)
    finally:
        for vk in reversed(pressed):
            try:
                _send_inputs([_make_vk_input(vk, True)])
            except Exception:
                pass

    return _json_text_result(
        {"ok": True, "keys": [str(k).strip().lower() for k in keys]}
    )


def tool_list_windows(args: dict[str, Any]) -> dict[str, Any]:
    include_minimized = bool(args.get("include_minimized", True))
    filter_title = args.get("filter_title")
    windows = _enum_windows_info(
        include_minimized=include_minimized,
        filter_title=str(filter_title) if filter_title is not None else None,
    )
    return _json_text_result({"count": len(windows), "windows": windows})


def tool_focus_window(args: dict[str, Any]) -> dict[str, Any]:
    target = _resolve_target_window(
        hwnd=args.get("hwnd"),
        title=args.get("title"),
    )
    focused = _focus_hwnd(target["hwnd"])
    updated = _resolve_target_window(hwnd=target["hwnd"])
    return _json_text_result(
        {
            "ok": True,
            "focused": focused,
            "hwnd": updated["hwnd"],
            "title": updated["title"],
            "rect": updated["rect"],
            "is_minimized": updated["is_minimized"],
            "is_maximized": updated["is_maximized"],
        }
    )


_SNAP_ACTIONS = frozenset(
    {
        "snap_left",
        "snap_right",
        "snap_top_left",
        "snap_top_right",
        "snap_bottom_left",
        "snap_bottom_right",
        "center",
    }
)
_WINDOW_ACTIONS = (
    "minimize",
    "maximize",
    "restore",
    "close",
    "move_resize",
    "snap_left",
    "snap_right",
    "snap_top_left",
    "snap_top_right",
    "snap_bottom_left",
    "snap_bottom_right",
    "center",
    "move_to_monitor",
)


def tool_window_action(args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "")).lower()
    if action not in _WINDOW_ACTIONS:
        raise ValueError(
            f"Unknown action: {action!r} (expected one of {', '.join(_WINDOW_ACTIONS)})."
        )
    target = _resolve_target_window(
        hwnd=args.get("hwnd"),
        title=args.get("title"),
    )
    hwnd = target["hwnd"]
    raw_monitor = args.get("monitor")
    monitor_arg = int(raw_monitor) if raw_monitor is not None else None
    extra_meta: dict[str, Any] = {}

    if action == "minimize":
        user32.ShowWindow(hwnd, SW_MINIMIZE)
    elif action == "maximize":
        user32.ShowWindow(hwnd, SW_MAXIMIZE)
    elif action == "restore":
        user32.ShowWindow(hwnd, SW_RESTORE)
    elif action == "close":
        if not user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
            err = ctypes.get_last_error()
            raise OSError(err, f"PostMessageW(WM_CLOSE) failed (WinError {err})")
    elif action == "move_resize":
        for key in ("x", "y", "width", "height"):
            if key not in args or args[key] is None:
                raise ValueError(f"window_action 'move_resize' requires '{key}'.")
        x = int(args["x"])
        y = int(args["y"])
        width = int(args["width"])
        height = int(args["height"])
        if width <= 0 or height <= 0:
            raise ValueError("width and height must be positive integers.")
        if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        if not user32.MoveWindow(hwnd, x, y, width, height, True):
            err = ctypes.get_last_error()
            raise OSError(err, f"MoveWindow failed (WinError {err})")
    elif action in _SNAP_ACTIONS:
        monitors = _get_monitors_info()
        cur_mon = _get_window_monitor(target["rect"], monitors)
        target_mon = _select_target_monitor(
            monitors, monitor_arg, cur_mon, cycle=False
        )
        was_min_or_max = bool(user32.IsIconic(hwnd) or user32.IsZoomed(hwnd))
        if was_min_or_max:
            user32.ShowWindow(hwnd, SW_RESTORE)
        cur_w = target["rect"]["width"]
        cur_h = target["rect"]["height"]
        if action == "center" and was_min_or_max:
            _wait_window_restored(hwnd)
            r = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(r)):
                cur_w = max(1, int(r.right - r.left))
                cur_h = max(1, int(r.bottom - r.top))
        nx, ny, nw, nh = _compute_snap_rect(
            target_mon["work_area"],
            action,
            cur_w,
            cur_h,
        )
        if not user32.MoveWindow(hwnd, nx, ny, nw, nh, True):
            err = ctypes.get_last_error()
            raise OSError(err, f"MoveWindow failed (WinError {err})")
        extra_meta = {
            "monitor": target_mon["index"],
            "rect": {"x": nx, "y": ny, "width": nw, "height": nh},
        }
    elif action == "move_to_monitor":
        monitors = _get_monitors_info()
        cur_mon = _get_window_monitor(target["rect"], monitors)
        target_mon = _select_target_monitor(
            monitors, monitor_arg, cur_mon, cycle=True
        )
        was_max = bool(user32.IsZoomed(hwnd))
        was_min = bool(user32.IsIconic(hwnd))
        if was_min or was_max:
            user32.ShowWindow(hwnd, SW_RESTORE)
        restored_rect = target["rect"]
        if was_min or was_max:
            r = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(r)):
                restored_rect = {
                    "x": int(r.left),
                    "y": int(r.top),
                    "width": max(1, int(r.right - r.left)),
                    "height": max(1, int(r.bottom - r.top)),
                }
        nx, ny, nw, nh = _compute_snap_rect(
            target_mon["work_area"],
            "center",
            restored_rect["width"],
            restored_rect["height"],
        )
        if not user32.MoveWindow(hwnd, nx, ny, nw, nh, True):
            err = ctypes.get_last_error()
            raise OSError(err, f"MoveWindow failed (WinError {err})")
        if was_max:
            user32.ShowWindow(hwnd, SW_MAXIMIZE)
        extra_meta = {
            "monitor": target_mon["index"],
            "maximized": was_max,
            "rect": {"x": nx, "y": ny, "width": nw, "height": nh},
        }

    return _json_text_result(
        {
            "ok": True,
            "action": action,
            "hwnd": hwnd,
            "title": target["title"],
            **extra_meta,
        }
    )


def tool_get_clipboard(_args: dict[str, Any]) -> dict[str, Any]:
    _require_windows()
    _open_clipboard_with_retry()
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return _json_text_result({"text": "", "has_text": False})
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return _json_text_result({"text": "", "has_text": False})
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            err = ctypes.get_last_error()
            raise OSError(err, f"GlobalLock failed (WinError {err})")
        try:
            byte_size = int(kernel32.GlobalSize(handle))
            if byte_size > 0:
                max_chars = byte_size // 2
                raw = ctypes.wstring_at(ptr, max_chars)
                text = raw.split("\x00", 1)[0]
            else:
                text = ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
        return _json_text_result({"text": text, "has_text": True})
    finally:
        user32.CloseClipboard()


def tool_set_clipboard(args: dict[str, Any]) -> dict[str, Any]:
    _require_windows()
    if "text" not in args or not isinstance(args["text"], str):
        raise ValueError("set_clipboard requires a string 'text' argument.")
    text = args["text"]
    data = text.encode("utf-16-le") + b"\x00\x00"

    _open_clipboard_with_retry()
    hmem = None
    ownership_transferred = False
    try:
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not hmem:
            err = ctypes.get_last_error()
            raise OSError(err, f"GlobalAlloc failed (WinError {err})")
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            err = ctypes.get_last_error()
            raise OSError(err, f"GlobalLock failed (WinError {err})")
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(hmem)

        if not user32.EmptyClipboard():
            err = ctypes.get_last_error()
            raise OSError(err, f"EmptyClipboard failed (WinError {err})")

        res = user32.SetClipboardData(CF_UNICODETEXT, hmem)
        if not res:
            err = ctypes.get_last_error()
            raise OSError(err, f"SetClipboardData failed (WinError {err})")
        ownership_transferred = True
    finally:
        if hmem is not None and not ownership_transferred:
            kernel32.GlobalFree(hmem)
        user32.CloseClipboard()

    return _json_text_result({"ok": True, "text_length": len(text)})


_APP_ALIASES: dict[str, str] = {
    "paramètres": "ms-settings:",
    "parametres": "ms-settings:",
    "settings": "ms-settings:",
    "son": "ms-settings:sound",
    "sound": "ms-settings:sound",
    "audio": "ms-settings:sound",
    "affichage": "ms-settings:display",
    "ecran": "ms-settings:display",
    "écran": "ms-settings:display",
    "display": "ms-settings:display",
    "bluetooth": "ms-settings:bluetooth",
    "wifi": "ms-settings:network-wifi",
    "wi-fi": "ms-settings:network-wifi",
    "couleurs": "ms-settings:personalization-colors",
    "theme": "ms-settings:personalization-colors",
    "thème": "ms-settings:personalization-colors",
    "store": "ms-windows-store:",
    "microsoft store": "ms-windows-store:",
    "calculatrice": "calc.exe",
    "calc": "calc.exe",
    "calculator": "calc.exe",
    "bloc-notes": "notepad.exe",
    "bloc notes": "notepad.exe",
    "notepad": "notepad.exe",
    "paint": "mspaint.exe",
    "explorateur": "explorer.exe",
    "explorer": "explorer.exe",
    "fichiers": "explorer.exe",
    "gestionnaire des tâches": "taskmgr.exe",
    "gestionnaire des taches": "taskmgr.exe",
    "taskmgr": "taskmgr.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "cmd": "cmd.exe",
    "powershell": "powershell.exe",
}

_START_MENU_LNK_CACHE: list[tuple[str, str]] | None = None
_START_APPS_CACHE: dict[str, str] | None = None


def _strip_accents(value: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", value) if not unicodedata.combining(ch)
    )


def _resolve_app_alias(target: str) -> str | None:
    """Resolve common French/English app and Windows Settings aliases."""
    if not isinstance(target, str):
        return None
    norm = " ".join(target.strip().lower().split())
    if not norm:
        return None
    if norm in _APP_ALIASES:
        return _APP_ALIASES[norm]
    norm_no_accents = _strip_accents(norm)
    if norm_no_accents in _APP_ALIASES:
        return _APP_ALIASES[norm_no_accents]
    return None


def _is_uri_target(target: str) -> bool:
    low = target.strip().lower()
    return "://" in low or low.startswith(("ms-settings:", "ms-windows-store:", "shell:"))


def _get_start_menu_lnks() -> list[tuple[str, str]]:
    global _START_MENU_LNK_CACHE
    if _START_MENU_LNK_CACHE is not None:
        return _START_MENU_LNK_CACHE
    entries: list[tuple[str, str]] = []
    roots = [
        os.path.join(os.environ.get("ProgramData", ""), "Microsoft", "Windows", "Start Menu", "Programs"),
        os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs"),
    ]
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        try:
            for dirpath, _dirnames, filenames in os.walk(root):
                for fname in filenames:
                    if fname.lower().endswith(".lnk"):
                        full = os.path.join(dirpath, fname)
                        stem = os.path.splitext(fname)[0].lower()
                        entries.append((stem, full))
        except Exception:
            continue
    _START_MENU_LNK_CACHE = entries
    return entries


def _lookup_start_menu_lnk(query: str) -> str | None:
    q = query.strip().lower()
    if not q:
        return None
    q_stem = Path(q).stem.lower()
    entries = _get_start_menu_lnks()
    for stem, full in entries:
        if stem == q or stem == q_stem:
            return full
    for stem, full in entries:
        if q in stem or (q_stem and q_stem in stem):
            return full
    return None


def _get_start_apps_map() -> dict[str, str]:
    global _START_APPS_CACHE
    if _START_APPS_CACHE is not None:
        return _START_APPS_CACHE
    apps: dict[str, str] = {}
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-StartApps | ConvertTo-Json -Compress"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout.strip())
            items = [data] if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for item in items:
                if isinstance(item, dict):
                    name = str(item.get("Name") or "").strip().lower()
                    appid = str(item.get("AppID") or "").strip()
                    if name and appid:
                        apps[name] = appid
    except Exception:
        pass
    _START_APPS_CACHE = apps
    return apps


def _lookup_start_app_id(query: str) -> str | None:
    q = query.strip().lower()
    if not q:
        return None
    apps = _get_start_apps_map()
    if q in apps:
        return apps[q]
    for name, appid in apps.items():
        if q in name:
            return appid
    return None


def tool_launch_app(args: dict[str, Any]) -> dict[str, Any]:
    target = args.get("target")
    if not isinstance(target, str) or not target.strip():
        raise ValueError("launch_app requires a non-empty string 'target'.")
    extra_args = args.get("args")
    if extra_args is not None:
        if not isinstance(extra_args, list) or not all(isinstance(a, str) for a in extra_args):
            raise ValueError("launch_app 'args' must be an array of strings.")
    else:
        extra_args = []
    focus_if_open = bool(args.get("focus_if_open", True))

    alias = _resolve_app_alias(target)
    resolved = alias if alias is not None else target

    if extra_args:
        popen_target = resolved if not _is_uri_target(resolved) else target
        proc = subprocess.Popen([popen_target, *extra_args], shell=False)
        return _json_text_result(
            {"ok": True, "target": popen_target, "args": extra_args, "pid": proc.pid, "method": "popen"}
        )

    _require_windows()

    # Focus existing open window when launching an app by name
    if focus_if_open and not _is_uri_target(target) and not os.path.exists(target):
        needles = [target.strip().lower()]
        if alias and not _is_uri_target(alias):
            alias_stem = Path(alias).stem.lower()
            if alias_stem and alias_stem not in needles:
                needles.append(alias_stem)
        windows = _enum_windows_info(include_minimized=True)
        matched_win: dict[str, Any] | None = None
        for w in windows:
            pname = (w.get("process_name") or "").lower()
            if any(n in pname for n in needles):
                matched_win = w
                break
        if matched_win is None:
            for w in windows:
                wtitle = (w.get("title") or "").lower()
                if any(n in wtitle for n in needles):
                    matched_win = w
                    break
        if matched_win is not None:
            _focus_hwnd(matched_win["hwnd"])
            return _json_text_result(
                {
                    "ok": True,
                    "target": target,
                    "method": "focused_existing",
                    "hwnd": matched_win["hwnd"],
                    "title": matched_win["title"],
                }
            )

    if _is_uri_target(resolved) or os.path.exists(resolved) or shutil.which(resolved):
        os.startfile(resolved)  # type: ignore[attr-defined]
        return _json_text_result({"ok": True, "target": resolved, "method": "startfile"})

    lnk_path = _lookup_start_menu_lnk(resolved) or (
        _lookup_start_menu_lnk(target) if resolved != target else None
    )
    if lnk_path:
        os.startfile(lnk_path)  # type: ignore[attr-defined]
        return _json_text_result({"ok": True, "target": lnk_path, "method": "start_menu_lnk"})

    appid = _lookup_start_app_id(target) or (
        _lookup_start_app_id(resolved) if resolved != target else None
    )
    if appid:
        shell_uri = f"shell:AppsFolder\\{appid}"
        os.startfile(shell_uri)  # type: ignore[attr-defined]
        return _json_text_result({"ok": True, "target": shell_uri, "method": "start_app"})

    os.startfile(resolved)  # type: ignore[attr-defined]
    return _json_text_result({"ok": True, "target": resolved, "method": "startfile"})


def tool_wait(args: dict[str, Any]) -> dict[str, Any]:
    if "seconds" not in args:
        raise ValueError("wait requires 'seconds'.")
    seconds = float(args["seconds"])
    if not math.isfinite(seconds):
        raise ValueError("seconds must be a finite number.")
    clamped = max(0.05, min(30.0, seconds))
    time.sleep(clamped)
    return _json_text_result({"ok": True, "slept_seconds": clamped})


# ---------------------------------------------------------------------------
# Tool Definitions & Dispatch Table (exact 24 tools)
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "get_screen_info",
        "description": "Get primary/virtual screen dimensions, per-monitor geometry and refresh rates, cursor position, foreground window, failsafe state, system metrics, and optional top processes/disks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_processes": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true (and psutil is available), also include top 8 processes by memory RSS and fixed disk partitions.",
                },
            },
        },
    },
    {
        "name": "take_screenshot",
        "description": "Capture a screenshot of the primary screen, all monitors, or a specific region and return it as a fast JPEG (default) or PNG image with metadata.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["primary", "all", "window", "region"],
                    "default": "primary",
                },
                "hwnd": {
                    "type": "integer",
                    "description": "Target window handle when mode='window' (defaults to foreground window).",
                },
                "title": {
                    "type": "string",
                    "description": "Target window title substring when mode='window'.",
                },
                "region": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "integer"},
                        "y": {"type": "integer"},
                        "width": {"type": "integer"},
                        "height": {"type": "integer"},
                    },
                    "required": ["x", "y", "width", "height"],
                },
                "max_width": {
                    "type": "integer",
                    "default": 896,
                    "description": "Resize proportionally to this width; 0 disables resizing.",
                },
                "format": {
                    "type": "string",
                    "enum": ["jpeg", "png"],
                    "default": "jpeg",
                    "description": "Image format ('jpeg' is ~15x smaller and much faster; 'png' is lossless).",
                },
                "quality": {
                    "type": "integer",
                    "default": 65,
                    "description": "JPEG quality (10..95, default 65).",
                },
                "fast": {
                    "type": "boolean",
                    "default": True,
                    "description": "Use fast COLORONCOLOR scaling (default True); False uses slower HALFTONE.",
                },
                "save_path": {"type": "string"},
            },
        },
    },
    {
        "name": "mouse_move",
        "description": "Move the mouse cursor to (x, y) in screen pixels or normalized 0..1000 coordinates.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "coord_space": {
                    "type": "string",
                    "enum": ["screen", "normalized"],
                    "default": "screen",
                },
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "mouse_click",
        "description": "Click the mouse button at optional (x, y) coordinates or at the current cursor position.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "coord_space": {
                    "type": "string",
                    "enum": ["screen", "normalized"],
                    "default": "screen",
                },
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "default": "left",
                },
                "clicks": {"type": "integer", "enum": [1, 2], "default": 1},
            },
        },
    },
    {
        "name": "mouse_drag",
        "description": "Drag smoothly from (start_x, start_y) to (end_x, end_y) while holding a mouse button.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "start_x": {"type": "number"},
                "start_y": {"type": "number"},
                "end_x": {"type": "number"},
                "end_y": {"type": "number"},
                "coord_space": {
                    "type": "string",
                    "enum": ["screen", "normalized"],
                    "default": "screen",
                },
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "default": "left",
                },
                "duration_ms": {"type": "integer", "default": 300},
                "steps": {"type": "integer", "default": 20},
            },
            "required": ["start_x", "start_y", "end_x", "end_y"],
        },
    },
    {
        "name": "mouse_scroll",
        "description": "Scroll vertically or horizontally. Positive delta scrolls up/right; negative scrolls down/left.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "delta": {"type": "number"},
                "direction": {
                    "type": "string",
                    "enum": ["vertical", "horizontal"],
                    "default": "vertical",
                },
                "x": {"type": "number"},
                "y": {"type": "number"},
                "coord_space": {
                    "type": "string",
                    "enum": ["screen", "normalized"],
                    "default": "screen",
                },
            },
            "required": ["delta"],
        },
    },
    {
        "name": "keyboard_type",
        "description": "Type Unicode text layout-independently. In 'auto' mode (default), long (>40 chars) or multi-line text uses safe clipboard paste (Ctrl+V) with backup/restore to avoid WinUI/Notepad drops; short text uses KEYEVENTF_UNICODE events.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "interval_ms": {"type": "integer", "default": 0},
                "method": {
                    "type": "string",
                    "enum": ["auto", "unicode", "paste"],
                    "default": "auto",
                    "description": "'auto' pastes long/multi-line text safely while preserving text/empty clipboards, 'unicode' forces KEYEVENTF_UNICODE (chunked when interval_ms=0), 'paste' forces Ctrl+V.",
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "keyboard_press",
        "description": "Press and release a single named key one or more times.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "count": {"type": "integer", "default": 1},
            },
            "required": ["key"],
        },
    },
    {
        "name": "keyboard_hotkey",
        "description": "Press a combination of 1 to 6 keys in order and release them in reverse order.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 6,
                }
            },
            "required": ["keys"],
        },
    },
    {
        "name": "list_windows",
        "description": "List visible top-level windows with titles, process info, bounds, and state flags.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_minimized": {"type": "boolean", "default": True},
                "filter_title": {"type": "string"},
            },
        },
    },
    {
        "name": "focus_window",
        "description": "Restore (if minimized) and bring a window to the foreground by hwnd or title substring.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer"},
                "title": {"type": "string"},
            },
        },
    },
    {
        "name": "window_action",
        "description": "Minimize, maximize, restore, close, move/resize, snap to halves/quadrants, center, or move a window across monitors by hwnd or title substring.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer"},
                "title": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": [
                        "minimize",
                        "maximize",
                        "restore",
                        "close",
                        "move_resize",
                        "snap_left",
                        "snap_right",
                        "snap_top_left",
                        "snap_top_right",
                        "snap_bottom_left",
                        "snap_bottom_right",
                        "center",
                        "move_to_monitor",
                    ],
                },
                "monitor": {
                    "type": "integer",
                    "description": "1-based monitor index (or 0 for primary). For move_to_monitor, omits to cycle to the next monitor.",
                },
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "get_clipboard",
        "description": "Read plain Unicode text from the Windows clipboard.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "set_clipboard",
        "description": "Write plain Unicode text to the Windows clipboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "launch_app",
        "description": "Launch an application, alias (French/English), Start Menu shortcut, UWP app, file, or URL safely without shell interpretation; optionally focuses an already-open matching window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}},
                "focus_if_open": {
                    "type": "boolean",
                    "default": True,
                    "description": "Focus an already-open matching window instead of launching a duplicate when target is an app name.",
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "wait",
        "description": "Pause execution for 0.05 to 30.0 seconds.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "seconds": {"type": "number"},
            },
            "required": ["seconds"],
        },
    },
    {
        "name": "batch_actions",
        "description": "Execute a sequence of 1 to 20 pc-control tool actions in a single round-trip, optionally ending with inline UI Automation inspection (ui_after) or a fast screenshot (screenshot_after).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 20,
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": {"type": "string"},
                            "args": {"type": "object"},
                        },
                        "required": ["tool"],
                    },
                },
                "ui_after": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, run inspect_ui after the last action and return UI elements inline (no screenshot needed).",
                },
                "ui_args": {
                    "type": "object",
                    "description": "Optional arguments passed to inspect_ui when ui_after is true.",
                },
                "screenshot_after": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, automatically capture a screenshot after the last action.",
                },
                "screenshot_args": {
                    "type": "object",
                    "description": "Optional arguments passed to take_screenshot when screenshot_after is true.",
                },
            },
            "required": ["actions"],
        },
    },
    {
        "name": "inspect_ui",
        "description": "Inspect live UI elements (buttons, inputs, links, tabs, list items, text) of a window via Windows UI Automation. Returns compact inline JSON with exact screen coordinates (cx, cy) without taking a screenshot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer"},
                "title": {"type": "string"},
                "interactive_only": {
                    "type": "boolean",
                    "default": True,
                    "description": "When true, returns interactive controls (Button, Edit, Hyperlink, ComboBox, ListItem, MenuItem, TabItem, CheckBox, RadioButton). Set include_text=true to also include visible Text nodes.",
                },
                "include_text": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also include visible Text labels (titles, prices, ratings, descriptions).",
                },
                "include_rect": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include bounding rectangle {x, y, w, h} for each element (omitted by default for compact output).",
                },
                "filter_text": {
                    "type": "string",
                    "description": "Case-insensitive substring filter on element name or automation id.",
                },
                "control_types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional subset of control types, e.g. ['Button', 'Edit', 'Hyperlink'].",
                },
                "max_elements": {"type": "integer", "default": 60},
            },
        },
    },
    {
        "name": "ui_click",
        "description": "Find a UI element by name via Windows UI Automation (optionally polling until it appears) and click its exact center coordinates across any monitor—no screenshot needed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Exact or case-insensitive substring of the element's accessible name.",
                },
                "hwnd": {"type": "integer"},
                "title": {"type": "string"},
                "control_type": {
                    "type": "string",
                    "description": "Optional control type filter (e.g. 'Button', 'Hyperlink', 'Edit', 'ComboBox', 'ListItem').",
                },
                "index": {"type": "integer", "default": 0},
                "button": {
                    "type": "string",
                    "enum": ["left", "right", "middle"],
                    "default": "left",
                },
                "clicks": {"type": "integer", "enum": [1, 2], "default": 1},
                "focus": {
                    "type": "boolean",
                    "default": True,
                    "description": "Bring the target window to the foreground before finding/clicking.",
                },
                "wait_timeout": {
                    "type": "number",
                    "default": 0.0,
                    "description": "Seconds (0..10) to poll every 60ms until the element appears before clicking.",
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "ui_wait_for",
        "description": "Poll a window via Windows UI Automation until an element matching 'name' appears, returning immediately with its coordinates instead of blindly sleeping.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "hwnd": {"type": "integer"},
                "title": {"type": "string"},
                "control_type": {"type": "string"},
                "include_text": {"type": "boolean", "default": True},
                "timeout": {"type": "number", "default": 5.0},
                "poll_ms": {"type": "integer", "default": 50},
            },
            "required": ["name"],
        },
    },
    {
        "name": "ui_select",
        "description": "Open a ComboBox/dropdown matching 'name' and select the ListItem/MenuItem matching 'option' via Windows UI Automation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "ComboBox/dropdown accessible name.",
                },
                "option": {
                    "type": "string",
                    "description": "ListItem/MenuItem option accessible name.",
                },
                "hwnd": {"type": "integer"},
                "title": {"type": "string"},
                "focus": {
                    "type": "boolean",
                    "default": True,
                    "description": "Bring the target window to the foreground before interacting.",
                },
                "wait_timeout": {
                    "type": "number",
                    "default": 3.0,
                    "description": "Seconds (0.1..10.0) to poll for dropdown and option.",
                },
            },
            "required": ["name", "option"],
        },
    },
    {
        "name": "ui_set_text",
        "description": "Click an Edit/ComboBox field matching 'name', optionally clear with Ctrl+A, type 'text' in a single batched SendInput, and optionally press Enter.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Edit/ComboBox field accessible name.",
                },
                "text": {
                    "type": "string",
                    "description": "Text to type into the field.",
                },
                "hwnd": {"type": "integer"},
                "title": {"type": "string"},
                "control_type": {"type": "string"},
                "clear": {"type": "boolean", "default": True},
                "submit": {"type": "boolean", "default": False},
                "focus": {
                    "type": "boolean",
                    "default": True,
                    "description": "Bring the target window to the foreground before interacting.",
                },
                "wait_timeout": {
                    "type": "number",
                    "default": 3.0,
                    "description": "Seconds (0.1..10.0) to poll for the field.",
                },
            },
            "required": ["name", "text"],
        },
    },
    {
        "name": "audio_control",
        "description": "Read or control Windows master or per-app speaker volume/mute state, list audio app sessions, or trigger instant media transport keys.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "get",
                        "set",
                        "mute",
                        "unmute",
                        "toggle_mute",
                        "step",
                        "list_apps",
                        "play_pause",
                        "next_track",
                        "prev_track",
                        "stop_media",
                    ],
                    "default": "get",
                },
                "volume": {
                    "type": "number",
                    "description": "Target volume percentage (0..100) for action='set'.",
                },
                "delta": {
                    "type": "number",
                    "description": "Volume step percentage (-100..100) for action='step'.",
                },
                "app": {
                    "type": "string",
                    "description": "Optional process name substring (e.g. 'discord', 'chrome', 'spotify') to control that app's volume/mute instead of master volume.",
                },
            },
        },
    },
    {
        "name": "overlay_control",
        "description": "Control the animated Gemini glowing border overlay shown across monitors while PC Control is active.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "show", "hide", "pulse"],
                    "default": "status",
                },
                "duration": {
                    "type": "number",
                    "description": "Duration in seconds (0.5..300.0) for 'pulse' (default 4.0) or optional auto-hide timer for 'show'.",
                },
            },
        },
    },
]


# ---------------------------------------------------------------------------
# Windows UI Automation (Fast Inline Element Inspection & Clicking)
# ---------------------------------------------------------------------------

_UIA_STATE: dict[str, Any] = {"initialized": False, "available": False}

_UIA_CONTROL_TYPES: dict[int, str] = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50007: "ListItem",
    50011: "MenuItem",
    50013: "RadioButton",
    50019: "TabItem",
    50020: "Text",
    50024: "TreeItem",
}
_UIA_NAME_TO_ID: dict[str, int] = {v.lower(): k for k, v in _UIA_CONTROL_TYPES.items()}
_UIA_INTERACTIVE_IDS: tuple[int, ...] = (
    50000,
    50002,
    50003,
    50004,
    50005,
    50007,
    50011,
    50013,
    50019,
    50024,
)
_UIA_ALL_IDS: tuple[int, ...] = _UIA_INTERACTIVE_IDS + (50020,)


def _get_uia() -> dict[str, Any]:
    if _UIA_STATE["initialized"]:
        if not _UIA_STATE["available"]:
            raise RuntimeError(
                f"Windows UI Automation unavailable: {_UIA_STATE.get('error', 'comtypes missing')}"
            )
        return _UIA_STATE

    _UIA_STATE["initialized"] = True
    try:
        import comtypes  # type: ignore[import-untyped]
        import comtypes.client  # type: ignore[import-untyped]

        try:
            comtypes.CoInitialize()
        except Exception:
            pass

        uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
        uia = comtypes.CoCreateInstance(
            uia_mod.CUIAutomation._reg_clsid_,
            interface=uia_mod.IUIAutomation,
            clsctx=comtypes.CLSCTX_INPROC_SERVER,
        )

        cache_req = uia.CreateCacheRequest()
        for prop_id in (30005, 30003, 30001, 30011, 30010, 30022):
            cache_req.AddProperty(prop_id)
        cache_req.TreeFilter = uia.ControlViewCondition

        not_offscreen = uia.CreatePropertyCondition(30022, False)
        inter_cond = uia.CreateAndCondition(
            uia.CreateOrConditionFromArray(
                [uia.CreatePropertyCondition(30003, ct) for ct in _UIA_INTERACTIVE_IDS]
            ),
            not_offscreen,
        )
        all_cond = uia.CreateAndCondition(
            uia.CreateOrConditionFromArray(
                [uia.CreatePropertyCondition(30003, ct) for ct in _UIA_ALL_IDS]
            ),
            not_offscreen,
        )

        _UIA_STATE.update(
            {
                "available": True,
                "uia": uia,
                "cache_req": cache_req,
                "not_offscreen": not_offscreen,
                "inter_cond": inter_cond,
                "all_cond": all_cond,
            }
        )
        return _UIA_STATE
    except Exception as exc:
        _UIA_STATE["available"] = False
        _UIA_STATE["error"] = str(exc)
        raise RuntimeError(f"Windows UI Automation unavailable: {exc}") from exc


def _resolve_uia_window(
    hwnd: int | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    if hwnd is None and not title:
        fg = int(user32.GetForegroundWindow() or 0)
        if not fg:
            raise ValueError("No foreground window found. Specify 'hwnd' or 'title'.")
        return _resolve_target_window(hwnd=fg)
    return _resolve_target_window(hwnd=hwnd, title=title)


def _query_ui_elements(
    hwnd: int,
    interactive_only: bool = True,
    include_text: bool = False,
    filter_text: str | None = None,
    control_types: list[str] | None = None,
    max_elements: int = 60,
    include_rect: bool = False,
) -> list[dict[str, Any]]:
    state = _get_uia()
    uia = state["uia"]
    cache_req = state["cache_req"]

    el = uia.ElementFromHandle(int(hwnd))
    if not el:
        return []

    if control_types:
        ct_ids = []
        for ct in control_types:
            cid = _UIA_NAME_TO_ID.get(str(ct).strip().lower())
            if cid is None:
                raise ValueError(
                    f"Unknown control_type: {ct!r}. Valid: {sorted(_UIA_CONTROL_TYPES.values())}"
                )
            ct_ids.append(cid)
        if len(ct_ids) == 1:
            cond = uia.CreateAndCondition(
                uia.CreatePropertyCondition(30003, ct_ids[0]),
                state["not_offscreen"],
            )
        else:
            cond = uia.CreateAndCondition(
                uia.CreateOrConditionFromArray(
                    [uia.CreatePropertyCondition(30003, cid) for cid in ct_ids]
                ),
                state["not_offscreen"],
            )
    elif include_text or not interactive_only:
        cond = state["all_cond"]
    else:
        cond = state["inter_cond"]

    arr = el.FindAllBuildCache(4, cond, cache_req)  # TreeScope_Descendants = 4
    total = int(arr.Length) if arr else 0
    needle = filter_text.strip().lower() if filter_text else None
    limit = max(1, min(200, int(max_elements)))

    results: list[dict[str, Any]] = []
    seen_interactive_keys: set[tuple[str, int, int]] = set()
    seen_exact: set[tuple[str, str, int, int]] = set()

    for i in range(total):
        if len(results) >= limit:
            break
        try:
            node = arr.GetElement(i)
            name = (node.CachedName or "").strip()
            auto_id = (node.CachedAutomationId or "").strip()
            if not name and not auto_id:
                continue
            ctype_id = int(node.CachedControlType)
            ctype = _UIA_CONTROL_TYPES.get(ctype_id, str(ctype_id))

            if needle is not None:
                if needle not in name.lower() and needle not in auto_id.lower():
                    continue

            rect = node.CachedBoundingRectangle
            rw = int(rect.right - rect.left)
            rh = int(rect.bottom - rect.top)
            if rw <= 0 or rh <= 0:
                continue

            cx = int(rect.left + rw // 2)
            cy = int(rect.top + rh // 2)
            short_name = name[:120]

            # Skip duplicate Text nodes that repeat an interactive parent right at the same spot
            if ctype == "Text" and (short_name.lower(), cx // 24, cy // 16) in seen_interactive_keys:
                continue

            exact_key = (ctype, short_name.lower(), cx // 8, cy // 8)
            if exact_key in seen_exact:
                continue
            seen_exact.add(exact_key)
            if ctype != "Text":
                seen_interactive_keys.add((short_name.lower(), cx // 24, cy // 16))

            item: dict[str, Any] = {
                "type": ctype,
                "name": short_name,
                "cx": cx,
                "cy": cy,
            }
            if include_rect:
                item["rect"] = {"x": int(rect.left), "y": int(rect.top), "w": rw, "h": rh}
            if auto_id:
                item["id"] = auto_id[:80]
            results.append(item)
        except Exception:
            continue

    return results


def _find_first_exact_ui_element(
    hwnd: int,
    name: str,
    control_type: str | None = None,
    include_rect: bool = False,
) -> dict[str, Any] | None:
    name_clean = name.strip()
    if not name_clean:
        return None
    try:
        state = _get_uia()
        uia = state["uia"]
        cache_req = state["cache_req"]
        el = uia.ElementFromHandle(int(hwnd))
        if not el:
            return None

        cond = uia.CreateAndCondition(
            uia.CreatePropertyConditionEx(30005, name_clean, 2),  # PropertyConditionFlags_IgnoreCase = 2
            state["not_offscreen"],
        )
        if control_type:
            cid = _UIA_NAME_TO_ID.get(str(control_type).strip().lower())
            if cid is None:
                return None
            cond = uia.CreateAndCondition(
                cond,
                uia.CreatePropertyCondition(30003, cid),
            )

        node = el.FindFirstBuildCache(4, cond, cache_req)  # TreeScope_Descendants = 4
        if not node:
            return None

        rect = node.CachedBoundingRectangle
        rw = int(rect.right - rect.left)
        rh = int(rect.bottom - rect.top)
        if rw <= 0 or rh <= 0:
            return None

        ctype_id = int(node.CachedControlType)
        ctype = _UIA_CONTROL_TYPES.get(ctype_id, str(ctype_id))
        node_name = (node.CachedName or "").strip()[:120]
        auto_id = (node.CachedAutomationId or "").strip()
        item: dict[str, Any] = {
            "type": ctype,
            "name": node_name,
            "cx": int(rect.left + rw // 2),
            "cy": int(rect.top + rh // 2),
        }
        if include_rect:
            item["rect"] = {"x": int(rect.left), "y": int(rect.top), "w": rw, "h": rh}
        if auto_id:
            item["id"] = auto_id[:80]
        return item
    except Exception:
        return None


def _find_matching_ui_elements(
    hwnd: int,
    name: str,
    control_type: str | None = None,
    include_text: bool = True,
    exact_fast_path: bool = True,
) -> list[dict[str, Any]]:
    needle = name.strip().lower()
    if not needle:
        raise ValueError("'name' must be a non-empty string.")
    if exact_fast_path:
        exact = _find_first_exact_ui_element(
            hwnd=hwnd,
            name=name,
            control_type=control_type,
            include_rect=False,
        )
        if exact is not None and (include_text or exact["type"] != "Text"):
            return [exact]
    ct_list = [control_type] if control_type else None
    elements = _query_ui_elements(
        hwnd=hwnd,
        interactive_only=not include_text,
        include_text=include_text,
        filter_text=needle,
        control_types=ct_list,
        max_elements=100,
    )
    # Sort: exact name match first, then interactive controls before plain Text
    elements.sort(
        key=lambda e: (
            0 if e["name"].lower() == needle else 1,
            1 if e["type"] == "Text" else 0,
        )
    )
    return elements


def tool_inspect_ui(args: dict[str, Any]) -> dict[str, Any]:
    _require_windows()
    win = _resolve_uia_window(hwnd=args.get("hwnd"), title=args.get("title"))
    interactive_only = bool(args.get("interactive_only", True))
    include_text = bool(args.get("include_text", False))
    include_rect = bool(args.get("include_rect", False))
    filter_text = args.get("filter_text")
    control_types = args.get("control_types")
    max_elements = int(args.get("max_elements", 60))

    if filter_text and "include_text" not in args:
        include_text = True

    elements = _query_ui_elements(
        hwnd=win["hwnd"],
        interactive_only=interactive_only,
        include_text=include_text,
        filter_text=str(filter_text) if filter_text is not None else None,
        control_types=[str(x) for x in control_types] if isinstance(control_types, list) else None,
        max_elements=max_elements,
        include_rect=include_rect,
    )
    return _json_text_result(
        {
            "ok": True,
            "window": {
                "hwnd": win["hwnd"],
                "title": win["title"],
                "rect": win["rect"],
                "is_minimized": win["is_minimized"],
            },
            "count": len(elements),
            "elements": elements,
        }
    )


def tool_ui_wait_for(args: dict[str, Any]) -> dict[str, Any]:
    _require_windows()
    if "name" not in args or not isinstance(args["name"], str):
        raise ValueError("ui_wait_for requires a string 'name'.")
    name = args["name"]
    control_type = args.get("control_type")
    include_text = bool(args.get("include_text", True))
    timeout = max(0.1, min(15.0, float(args.get("timeout", 5.0))))
    poll_s = max(0.025, min(1.0, int(args.get("poll_ms", 50)) / 1000.0))

    deadline = time.perf_counter() + timeout
    t0 = time.perf_counter()
    last_win: dict[str, Any] | None = None
    cached_win: dict[str, Any] | None = None

    while True:
        try:
            if cached_win is None or not user32.IsWindow(cached_win["hwnd"]):
                cached_win = _resolve_uia_window(hwnd=args.get("hwnd"), title=args.get("title"))
            win = cached_win
            last_win = win
            matches = _find_matching_ui_elements(
                hwnd=win["hwnd"],
                name=name,
                control_type=str(control_type) if control_type else None,
                include_text=include_text,
            )
            if matches:
                return _json_text_result(
                    {
                        "ok": True,
                        "found": True,
                        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                        "window": {"hwnd": win["hwnd"], "title": win["title"]},
                        "match": matches[0],
                        "match_count": len(matches),
                    }
                )
        except ValueError:
            cached_win = None
        if time.perf_counter() >= deadline:
            break
        time.sleep(poll_s)

    raise TimeoutError(
        f"UI element matching {name!r} not found within {timeout:.1f}s"
        + (f" in window {last_win['title']!r}." if last_win else ".")
    )


def tool_ui_click(args: dict[str, Any]) -> dict[str, Any]:
    _require_windows()
    if "name" not in args or not isinstance(args["name"], str):
        raise ValueError("ui_click requires a string 'name'.")
    name = args["name"]
    control_type = args.get("control_type")
    index = max(0, int(args.get("index", 0)))
    button = str(args.get("button", "left"))
    clicks = int(args.get("clicks", 1))
    focus = bool(args.get("focus", True))
    wait_timeout = max(0.0, min(10.0, float(args.get("wait_timeout", 0.0))))

    check_failsafe()
    win = _resolve_uia_window(hwnd=args.get("hwnd"), title=args.get("title"))
    if focus:
        was_min = win.get("is_minimized", False)
        _focus_hwnd(win["hwnd"])
        if was_min:
            _wait_window_restored(win["hwnd"])

    deadline = time.perf_counter() + wait_timeout
    matches: list[dict[str, Any]] = []
    while True:
        matches = _find_matching_ui_elements(
            hwnd=win["hwnd"],
            name=name,
            control_type=str(control_type) if control_type else None,
            include_text=True,
            exact_fast_path=(index == 0),
        )
        if len(matches) > index or time.perf_counter() >= deadline:
            break
        time.sleep(0.06)

    if len(matches) <= index:
        raise ValueError(
            f"No UI element matching {name!r} (index={index}) found in window {win['title']!r}."
        )

    chosen = matches[index]
    down_flag, up_flag = _button_flags(button)
    check_failsafe()
    _set_cursor_pos(chosen["cx"], chosen["cy"])
    time.sleep(0.002)
    for i in range(clicks):
        _send_inputs([_make_mouse_input(down_flag), _make_mouse_input(up_flag)])
        if i < clicks - 1:
            time.sleep(0.05)

    return _json_text_result(
        {
            "ok": True,
            "clicked": chosen,
            "button": button.lower(),
            "clicks": clicks,
            "window": {"hwnd": win["hwnd"], "title": win["title"]},
        }
    )


def _is_same_ui_element(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return (
        a.get("type") == b.get("type")
        and a.get("name", "").lower() == b.get("name", "").lower()
        and abs(int(a.get("cx", 0)) - int(b.get("cx", 0))) <= 4
        and abs(int(a.get("cy", 0)) - int(b.get("cy", 0))) <= 4
    )


def tool_ui_select(args: dict[str, Any]) -> dict[str, Any]:
    _require_windows()
    name = args.get("name")
    option = args.get("option")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("ui_select requires a non-empty string 'name'.")
    if not isinstance(option, str) or not option.strip():
        raise ValueError("ui_select requires a non-empty string 'option'.")
    focus = bool(args.get("focus", True))
    wait_timeout = max(0.1, min(10.0, float(args.get("wait_timeout", 3.0))))

    check_failsafe()
    win = _resolve_uia_window(hwnd=args.get("hwnd"), title=args.get("title"))
    if focus:
        was_min = win.get("is_minimized", False)
        _focus_hwnd(win["hwnd"])
        if was_min:
            _wait_window_restored(win["hwnd"])

    deadline = time.perf_counter() + wait_timeout
    dropdown_el: dict[str, Any] | None = None
    while True:
        matches = _find_matching_ui_elements(
            hwnd=win["hwnd"],
            name=name,
            control_type="ComboBox",
            include_text=False,
        )
        if not matches:
            matches = _find_matching_ui_elements(
                hwnd=win["hwnd"],
                name=name,
                control_type=None,
                include_text=True,
            )
        if matches:
            dropdown_el = matches[0]
            break
        if time.perf_counter() >= deadline:
            break
        time.sleep(0.06)

    if dropdown_el is None:
        raise ValueError(
            f"No dropdown element matching {name!r} found in window {win['title']!r}."
        )

    down_flag, up_flag = _button_flags("left")
    check_failsafe()
    _set_cursor_pos(dropdown_el["cx"], dropdown_el["cy"])
    time.sleep(0.002)
    _send_inputs([_make_mouse_input(down_flag), _make_mouse_input(up_flag)])

    time.sleep(0.04)
    same_name = option.strip().lower() == name.strip().lower()
    opt_deadline = time.perf_counter() + wait_timeout
    option_el: dict[str, Any] | None = None
    while True:
        candidates: list[dict[str, Any]] = []
        for ct in ("ListItem", "MenuItem"):
            found = _find_matching_ui_elements(
                hwnd=win["hwnd"],
                name=option,
                control_type=ct,
                include_text=False,
                exact_fast_path=not same_name,
            )
            candidates = [c for c in found if not _is_same_ui_element(c, dropdown_el)]
            if candidates:
                break
        if not candidates:
            found = _find_matching_ui_elements(
                hwnd=win["hwnd"],
                name=option,
                control_type=None,
                include_text=True,
                exact_fast_path=not same_name,
            )
            candidates = [c for c in found if not _is_same_ui_element(c, dropdown_el)]
        if candidates:
            option_el = candidates[0]
            break
        if time.perf_counter() >= opt_deadline:
            break
        time.sleep(0.06)

    if option_el is None:
        raise ValueError(
            f"No option element matching {option!r} found after opening {name!r} in window {win['title']!r}."
        )

    check_failsafe()
    _set_cursor_pos(option_el["cx"], option_el["cy"])
    time.sleep(0.002)
    _send_inputs([_make_mouse_input(down_flag), _make_mouse_input(up_flag)])

    return _json_text_result(
        {
            "ok": True,
            "dropdown": dropdown_el,
            "selected": option_el,
            "window": {"hwnd": win["hwnd"], "title": win["title"]},
        }
    )


def tool_ui_set_text(args: dict[str, Any]) -> dict[str, Any]:
    _require_windows()
    name = args.get("name")
    text = args.get("text")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("ui_set_text requires a non-empty string 'name'.")
    if not isinstance(text, str):
        raise ValueError("ui_set_text requires a string 'text' argument.")
    control_type = args.get("control_type")
    clear = bool(args.get("clear", True))
    submit = bool(args.get("submit", False))
    focus = bool(args.get("focus", True))
    wait_timeout = max(0.1, min(10.0, float(args.get("wait_timeout", 3.0))))

    check_failsafe()
    win = _resolve_uia_window(hwnd=args.get("hwnd"), title=args.get("title"))
    if focus:
        was_min = win.get("is_minimized", False)
        _focus_hwnd(win["hwnd"])
        if was_min:
            _wait_window_restored(win["hwnd"])

    deadline = time.perf_counter() + wait_timeout
    target_el: dict[str, Any] | None = None
    while True:
        matches: list[dict[str, Any]] = []
        if control_type:
            matches = _find_matching_ui_elements(
                hwnd=win["hwnd"],
                name=name,
                control_type=str(control_type),
                include_text=True,
            )
        else:
            for ct in ("Edit", "ComboBox"):
                matches = _find_matching_ui_elements(
                    hwnd=win["hwnd"],
                    name=name,
                    control_type=ct,
                    include_text=False,
                )
                if matches:
                    break
            if not matches:
                matches = _find_matching_ui_elements(
                    hwnd=win["hwnd"],
                    name=name,
                    control_type=None,
                    include_text=True,
                )
        if matches:
            target_el = matches[0]
            break
        if time.perf_counter() >= deadline:
            break
        time.sleep(0.06)

    if target_el is None:
        raise ValueError(
            f"No UI field matching {name!r} found in window {win['title']!r}."
        )

    down_flag, up_flag = _button_flags("left")
    check_failsafe()
    _set_cursor_pos(target_el["cx"], target_el["cy"])
    time.sleep(0.002)
    _send_inputs([_make_mouse_input(down_flag), _make_mouse_input(up_flag)])

    if clear:
        _send_inputs(
            [
                _make_vk_input(VK_MAP["ctrl"], False),
                _make_vk_input(VK_MAP["a"], False),
                _make_vk_input(VK_MAP["a"], True),
                _make_vk_input(VK_MAP["ctrl"], True),
            ]
        )
        time.sleep(0.02)

    tool_keyboard_type({"text": text, "interval_ms": 0})

    if submit:
        _send_inputs(
            [
                _make_vk_input(VK_MAP["enter"], False),
                _make_vk_input(VK_MAP["enter"], True),
            ]
        )

    return _json_text_result(
        {
            "ok": True,
            "target": target_el,
            "text_length": len(text),
            "cleared": clear,
            "submitted": submit,
            "window": {"hwnd": win["hwnd"], "title": win["title"]},
        }
    )


_MEDIA_ACTION_VKS: dict[str, str] = {
    "play_pause": "media_play_pause",
    "next_track": "media_next",
    "prev_track": "media_prev",
    "stop_media": "media_stop",
}
_AUDIO_ACTIONS = (
    "get",
    "set",
    "mute",
    "unmute",
    "toggle_mute",
    "step",
    "list_apps",
    "play_pause",
    "next_track",
    "prev_track",
    "stop_media",
)


def tool_audio_control(args: dict[str, Any]) -> dict[str, Any]:
    _require_windows()
    action = str(args.get("action", "get")).strip().lower()
    if action not in _AUDIO_ACTIONS:
        raise ValueError(
            f"Unknown audio action: {action!r} "
            f"(expected one of {', '.join(_AUDIO_ACTIONS)})."
        )

    if action in _MEDIA_ACTION_VKS:
        check_failsafe()
        vk = VK_MAP[_MEDIA_ACTION_VKS[action]]
        _send_inputs([_make_vk_input(vk, False), _make_vk_input(vk, True)])
        return _json_text_result({"ok": True, "action": action})

    try:
        from pycaw.pycaw import AudioUtilities  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "audio_control requires 'pycaw' to be installed."
        ) from exc

    try:
        import comtypes  # type: ignore[import-untyped]

        comtypes.CoInitialize()
    except Exception:
        pass

    if action == "list_apps":
        apps: list[dict[str, Any]] = []
        for s in AudioUtilities.GetAllSessions():
            if not s.Process:
                continue
            try:
                sv = s.SimpleAudioVolume
                apps.append(
                    {
                        "process": str(s.Process.name()),
                        "pid": int(s.Process.pid),
                        "volume": int(round(float(sv.GetMasterVolume()) * 100)),
                        "muted": bool(sv.GetMute()),
                    }
                )
            except Exception:
                continue
        return _json_text_result({"ok": True, "apps": apps})

    raw_app = args.get("app")
    app = raw_app.strip() if isinstance(raw_app, str) and raw_app.strip() else None

    if app is not None:
        app_lower = app.lower()
        matched_sessions = []
        for s in AudioUtilities.GetAllSessions():
            if not s.Process:
                continue
            try:
                if app_lower in str(s.Process.name()).lower():
                    matched_sessions.append(s)
            except Exception:
                continue
        if not matched_sessions:
            raise ValueError(f"No audio session matching {app!r} found.")

        if action == "set":
            if "volume" not in args or args["volume"] is None:
                raise ValueError("audio_control 'set' requires 'volume' (0..100).")
            level = float(args["volume"])
            if not math.isfinite(level):
                raise ValueError("volume must be a finite number.")
            scalar = max(0.0, min(1.0, level / 100.0))
            for s in matched_sessions:
                s.SimpleAudioVolume.SetMasterVolume(scalar, None)
        elif action == "mute":
            for s in matched_sessions:
                s.SimpleAudioVolume.SetMute(1, None)
        elif action == "unmute":
            for s in matched_sessions:
                s.SimpleAudioVolume.SetMute(0, None)
        elif action == "toggle_mute":
            for s in matched_sessions:
                sv = s.SimpleAudioVolume
                sv.SetMute(0 if bool(sv.GetMute()) else 1, None)
        elif action == "step":
            if "delta" not in args or args["delta"] is None:
                raise ValueError("audio_control 'step' requires 'delta' (-100..100).")
            delta = float(args["delta"])
            if not math.isfinite(delta):
                raise ValueError("delta must be a finite number.")
            clamped_delta = max(-100.0, min(100.0, delta))
            for s in matched_sessions:
                sv = s.SimpleAudioVolume
                cur = float(sv.GetMasterVolume())
                scalar = max(0.0, min(1.0, cur + clamped_delta / 100.0))
                sv.SetMasterVolume(scalar, None)

        vols: list[float] = []
        mutes: list[bool] = []
        for s in matched_sessions:
            sv = s.SimpleAudioVolume
            vols.append(float(sv.GetMasterVolume()))
            mutes.append(bool(sv.GetMute()))

        return _json_text_result(
            {
                "ok": True,
                "app": app,
                "matched_sessions": len(matched_sessions),
                "volume": int(round((sum(vols) / len(vols)) * 100)),
                "muted": all(mutes),
            }
        )

    vol = AudioUtilities.GetSpeakers().EndpointVolume

    if action == "set":
        if "volume" not in args or args["volume"] is None:
            raise ValueError("audio_control 'set' requires 'volume' (0..100).")
        level = float(args["volume"])
        if not math.isfinite(level):
            raise ValueError("volume must be a finite number.")
        scalar = max(0.0, min(1.0, level / 100.0))
        vol.SetMasterVolumeLevelScalar(scalar, None)
    elif action == "mute":
        vol.SetMute(1, None)
    elif action == "unmute":
        vol.SetMute(0, None)
    elif action == "toggle_mute":
        vol.SetMute(0 if bool(vol.GetMute()) else 1, None)
    elif action == "step":
        if "delta" not in args or args["delta"] is None:
            raise ValueError("audio_control 'step' requires 'delta' (-100..100).")
        delta = float(args["delta"])
        if not math.isfinite(delta):
            raise ValueError("delta must be a finite number.")
        clamped_delta = max(-100.0, min(100.0, delta))
        cur = float(vol.GetMasterVolumeLevelScalar())
        scalar = max(0.0, min(1.0, cur + clamped_delta / 100.0))
        vol.SetMasterVolumeLevelScalar(scalar, None)

    return _json_text_result(
        {
            "ok": True,
            "volume": int(round(vol.GetMasterVolumeLevelScalar() * 100)),
            "muted": bool(vol.GetMute()),
        }
    )


def tool_batch_actions(args: dict[str, Any]) -> dict[str, Any]:
    actions = args.get("actions")
    if not isinstance(actions, list) or not (1 <= len(actions) <= 20):
        raise ValueError("batch_actions requires 'actions' as an array of 1 to 20 steps.")
    ui_after = bool(args.get("ui_after", False))
    ui_args = args.get("ui_args")
    if ui_args is not None and not isinstance(ui_args, dict):
        raise ValueError("ui_args must be an object when provided.")
    screenshot_after = bool(args.get("screenshot_after", False))
    screenshot_args = args.get("screenshot_args")
    if screenshot_args is not None and not isinstance(screenshot_args, dict):
        raise ValueError("screenshot_args must be an object when provided.")

    step_results: list[dict[str, Any]] = []
    last_image_block: dict[str, Any] | None = None

    for idx, step in enumerate(actions):
        if not isinstance(step, dict):
            raise ValueError(f"Action at index {idx} must be an object.")
        sub_tool = step.get("tool")
        sub_args = step.get("args") or {}
        if not isinstance(sub_tool, str) or sub_tool == "batch_actions" or sub_tool not in TOOL_HANDLERS:
            raise ValueError(f"Unsupported batch sub-tool at index {idx}: {sub_tool!r}")
        if not isinstance(sub_args, dict):
            raise ValueError(f"args at index {idx} must be an object.")

        res = TOOL_HANDLERS[sub_tool](sub_args)
        text_payload: Any = None
        for block in res.get("content", []):
            if block.get("type") == "text":
                try:
                    text_payload = json.loads(block.get("text", "{}"))
                except Exception:
                    text_payload = block.get("text")
            elif block.get("type") == "image":
                last_image_block = block
        step_results.append({"index": idx, "tool": sub_tool, "result": text_payload})

    if ui_after:
        ui_res = tool_inspect_ui(ui_args or {})
        ui_payload: Any = None
        for block in ui_res.get("content", []):
            if block.get("type") == "text":
                try:
                    ui_payload = json.loads(block.get("text", "{}"))
                except Exception:
                    ui_payload = block.get("text")
        step_results.append({"index": len(step_results), "tool": "inspect_ui", "result": ui_payload})

    if screenshot_after:
        shot_res = tool_take_screenshot(screenshot_args or {})
        shot_meta: Any = None
        for block in shot_res.get("content", []):
            if block.get("type") == "text":
                try:
                    shot_meta = json.loads(block.get("text", "{}"))
                except Exception:
                    shot_meta = block.get("text")
            elif block.get("type") == "image":
                last_image_block = block
        step_results.append({"index": len(step_results), "tool": "take_screenshot", "result": shot_meta})

    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": json.dumps({"ok": True, "steps": step_results}, ensure_ascii=False),
        }
    ]
    if last_image_block is not None:
        content.append(last_image_block)
    return {"content": content}


# ---------------------------------------------------------------------------
# Gemini Glowing Border Overlay (Lazy, Error-Proof Integration)
# ---------------------------------------------------------------------------

_OVERLAY_ACTIVE_TOOLS = {
    "take_screenshot",
    "mouse_move",
    "mouse_click",
    "mouse_drag",
    "mouse_scroll",
    "keyboard_type",
    "keyboard_press",
    "keyboard_hotkey",
    "focus_window",
    "window_action",
    "launch_app",
    "batch_actions",
    "inspect_ui",
    "ui_click",
    "ui_wait_for",
    "ui_select",
    "ui_set_text",
    "audio_control",
}


def _get_overlay_safe() -> Any | None:
    try:
        server_dir = str(Path(__file__).resolve().parent)
        if server_dir not in sys.path:
            sys.path.insert(0, server_dir)
        from gemini_overlay import get_overlay  # type: ignore[import-not-found]

        return get_overlay()
    except Exception:
        return None


def tool_overlay_control(args: dict[str, Any]) -> dict[str, Any]:
    ov = _get_overlay_safe()
    if ov is None:
        raise RuntimeError("Gemini overlay module is unavailable.")

    action = str(args.get("action", "status")).strip().lower()
    raw_duration = args.get("duration")

    if action == "status":
        st = ov.status()
    elif action == "show":
        duration = float(raw_duration) if raw_duration is not None else None
        if duration is not None and not math.isfinite(duration):
            raise ValueError("duration must be a finite number.")
        st = ov.show(duration=duration)
    elif action == "hide":
        st = ov.hide()
    elif action == "pulse":
        duration = float(raw_duration) if raw_duration is not None else 4.0
        if not math.isfinite(duration):
            raise ValueError("duration must be a finite number.")
        st = ov.pulse(duration=duration)
    else:
        raise ValueError(
            f"Unknown overlay action: {action!r} "
            "(expected 'status', 'show', 'hide', or 'pulse')."
        )

    return _json_text_result({"ok": True, **st})


TOOL_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "get_screen_info": tool_get_screen_info,
    "take_screenshot": tool_take_screenshot,
    "mouse_move": tool_mouse_move,
    "mouse_click": tool_mouse_click,
    "mouse_drag": tool_mouse_drag,
    "mouse_scroll": tool_mouse_scroll,
    "keyboard_type": tool_keyboard_type,
    "keyboard_press": tool_keyboard_press,
    "keyboard_hotkey": tool_keyboard_hotkey,
    "list_windows": tool_list_windows,
    "focus_window": tool_focus_window,
    "window_action": tool_window_action,
    "get_clipboard": tool_get_clipboard,
    "set_clipboard": tool_set_clipboard,
    "launch_app": tool_launch_app,
    "wait": tool_wait,
    "batch_actions": tool_batch_actions,
    "inspect_ui": tool_inspect_ui,
    "ui_click": tool_ui_click,
    "ui_wait_for": tool_ui_wait_for,
    "ui_select": tool_ui_select,
    "ui_set_text": tool_ui_set_text,
    "audio_control": tool_audio_control,
    "overlay_control": tool_overlay_control,
}


# ---------------------------------------------------------------------------
# JSON-RPC 2.0 Stdio Server Loop
# ---------------------------------------------------------------------------


def _write_message(msg: dict[str, Any]) -> None:
    payload = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _handle_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    is_notification = ("id" not in msg) or (method == "notifications/initialized")
    req_id = msg.get("id")
    params = msg.get("params")
    if not isinstance(params, dict):
        params = {}

    if is_notification:
        if method == "notifications/initialized":
            try:
                _ensure_gdiplus()
            except Exception:
                pass
            try:
                _get_uia()
            except Exception:
                pass
        return None

    if not isinstance(method, str):
        return _error_response(req_id, -32600, "Invalid Request: missing method")

    if method == "initialize":
        proto = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(tool_name, str) or tool_name not in TOOL_HANDLERS:
            err_text = f"Unknown tool: {tool_name!r}"
            _write_audit_log(str(tool_name), arguments if isinstance(arguments, dict) else {}, False, err_text)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": err_text, "type": "ValueError"},
                                ensure_ascii=False,
                            ),
                        }
                    ],
                    "isError": True,
                },
            }
        if not isinstance(arguments, dict):
            err_text = "Tool arguments must be a JSON object."
            _write_audit_log(tool_name, {}, False, err_text)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": err_text, "type": "ValueError"},
                                ensure_ascii=False,
                            ),
                        }
                    ],
                    "isError": True,
                },
            }

        handler = TOOL_HANDLERS[tool_name]
        ov = _get_overlay_safe() if tool_name in _OVERLAY_ACTIVE_TOOLS else None
        if ov is not None:
            try:
                ov.pulse(3.5)
            except Exception:
                pass
        try:
            result = handler(arguments)
            if ov is not None:
                try:
                    ov.pulse(3.5)
                except Exception:
                    pass
            _write_audit_log(tool_name, arguments, True)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            if isinstance(exc, FailsafeTriggeredError):
                try:
                    ov_fs = ov if ov is not None else _get_overlay_safe()
                    if ov_fs is not None:
                        ov_fs.hide()
                except Exception:
                    pass
            _write_audit_log(tool_name, arguments, False, f"{type(exc).__name__}: {exc}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": str(exc), "type": type(exc).__name__},
                                ensure_ascii=False,
                            ),
                        }
                    ],
                    "isError": True,
                },
            }

    return _error_response(req_id, -32601, f"Method not found: {method}")


def main() -> None:
    stdin = sys.stdin.buffer
    while True:
        raw_line = stdin.readline()
        if not raw_line:
            break
        if not raw_line.strip():
            continue
        try:
            text = raw_line.decode("utf-8")
            msg = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            _write_message(_error_response(None, -32700, f"Parse error: {exc}"))
            continue

        if not isinstance(msg, dict):
            _write_message(_error_response(None, -32600, "Invalid Request: expected JSON object"))
            continue

        response = _handle_request(msg)
        if response is not None:
            _write_message(response)


if __name__ == "__main__":
    main()
