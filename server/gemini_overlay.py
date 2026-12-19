"""Animated, click-through, screenshot-invisible Google Pixel Gemini screen glow.

Pure Python 3.13 Win32 implementation using ``ctypes`` (``user32``, ``gdi32``,
``kernel32``) with zero external dependencies. Renders a lush, velvety 48 px
clockwise-flowing Gemini aurora glow with 32 px rounded SDF screen corners and
a subtle white-lifted specular rim sheen along all 4 edges of every connected
monitor using pre-allocated 32-bit premultiplied BGRA DIB sections and
``UpdateLayeredWindow``.

Windows are created with ``WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST |
WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`` and ``WDA_EXCLUDEFROMCAPTURE`` so the
overlay never intercepts input, never steals focus, never appears in Alt-Tab,
and is excluded from screenshots/captures.
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
from ctypes import wintypes
import math
import os
import sys
import threading
import time
from typing import Any
import weakref

# ---------------------------------------------------------------------------
# Public constants & pure geometry/color helpers
# ---------------------------------------------------------------------------

BORDER_THICKNESS = 48
CORNER_RADIUS = 12

# Electric Blue -> Luminous Cyan -> Vibrant Indigo -> Gemini Violet -> Rose/Magenta -> Sky Blue
GEMINI_STOPS: list[tuple[int, int, int]] = [
    (0x42, 0x85, 0xF4),  # #4285F4 Electric Blue
    (0x4F, 0xC3, 0xF7),  # #4FC3F7 Luminous Cyan
    (0x63, 0x66, 0xF1),  # #6366F1 Vibrant Indigo
    (0xA8, 0x55, 0xF7),  # #A855F7 Gemini Violet
    (0xEC, 0x48, 0x99),  # #EC4899 Soft Rose/Magenta
    (0x60, 0xA5, 0xFA),  # #60A5FA Sky Blue
]

_LUT_SIZE = 512
_LUT_MASK = _LUT_SIZE - 1
_MIN_DURATION = 0.2
_MAX_DURATION = 300.0
_FRAME_INTERVAL = 1.0 / 30.0  # ~30 FPS
_FADE_IN_SECONDS = 0.30
_FADE_OUT_SECONDS = 0.45
_FLOW_SPEED = 0.18  # revolutions per second
_TOPMOST_REFRESH_INTERVAL = 1.5
_CLASS_NAME = "GeminiControlOverlayStrip"
_MAX_WHITE_LIFT = 0.78
_RIM_CUTOFF_DEPTH = 7.0


def build_gradient_lut(size: int = 512) -> list[tuple[int, int, int]]:
    """Build a cyclic RGB lookup table interpolated across ``GEMINI_STOPS``.

    Args:
        size: Exact number of ``(r, g, b)`` entries to generate.

    Returns:
        A list of exactly ``size`` integer ``(r, g, b)`` tuples clamped to
        ``[0, 255]``.
    """
    n_out = int(size)
    if n_out <= 0:
        return []
    n_stops = len(GEMINI_STOPS)
    lut: list[tuple[int, int, int]] = []
    for i in range(n_out):
        pos = (i / n_out) * n_stops
        idx0 = int(pos) % n_stops
        idx1 = (idx0 + 1) % n_stops
        frac = pos - int(pos)
        smooth = frac * frac * (3.0 - 2.0 * frac)
        r0, g0, b0 = GEMINI_STOPS[idx0]
        r1, g1, b1 = GEMINI_STOPS[idx1]
        r = max(0, min(255, round(r0 + (r1 - r0) * smooth)))
        g = max(0, min(255, round(g0 + (g1 - g0) * smooth)))
        b = max(0, min(255, round(b0 + (b1 - b0) * smooth)))
        lut.append((r, g, b))
    return lut


def compute_monitor_strips(
    x: int,
    y: int,
    w: int,
    h: int,
    thickness: int = BORDER_THICKNESS,
) -> list[dict[str, Any]]:
    """Compute the 4 non-overlapping edge strips covering a monitor border.

    Args:
        x: Monitor left coordinate in virtual-screen pixels.
        y: Monitor top coordinate in virtual-screen pixels.
        w: Monitor width in pixels.
        h: Monitor height in pixels.
        thickness: Desired border thickness in pixels.

    Returns:
        A list of exactly 4 dicts (``top``, ``bottom``, ``left``, ``right``),
        each containing ``edge``, ``x``, ``y``, ``width``, and ``height``.
    """
    t = max(1, min(int(thickness), max(1, min(w, h) // 2)))
    side_h = max(1, h - 2 * t)
    return [
        {"edge": "top", "x": x, "y": y, "width": w, "height": t},
        {"edge": "bottom", "x": x, "y": y + h - t, "width": w, "height": t},
        {"edge": "left", "x": x, "y": y + t, "width": t, "height": side_h},
        {"edge": "right", "x": x + w - t, "y": y + t, "width": t, "height": side_h},
    ]


def _clamp_duration(duration: float) -> float:
    return max(_MIN_DURATION, min(_MAX_DURATION, float(duration)))


def _alpha_at_depth(depth: float, thickness: int) -> float:
    """Compute the continuous multi-zone inward glow alpha in ``[0.0, 255.0]``.

    Zones across the tuned 48 px reference profile:
    - Outer ``0..3 px``: intense bright rim (``255..~224``).
    - Mid ``4..18 px``: velvety exponential decay (``~212..~76``).
    - Inner ``19..47 px``: whisper-soft haze tapering smoothly to ``0`` at
      ``d = thickness - 1`` (zero hard inner cutoff).
    """
    max_d = max(1, int(thickness) - 1)
    if depth <= 0.0:
        return 255.0
    if depth >= max_d:
        return 0.0
    x = (depth / max_d) * 47.0
    base = 1.0 - (1.0 - math.exp(-0.083 * x)) ** 1.40
    if x > 18.0:
        t_w = (x - 18.0) / 29.0
        env = 1.0 - t_w * t_w * (3.0 - 2.0 * t_w)
    else:
        env = 1.0
    return max(0.0, min(255.0, 255.0 * base * env))


def _build_alpha_curve(thickness: int) -> list[int]:
    """Return an outer-to-inner integer alpha curve of length ``thickness``."""
    count = max(1, int(thickness))
    if count == 1:
        return [255]
    return [round(_alpha_at_depth(float(d), count)) for d in range(count)]


def _build_sheen_profile(size: int) -> list[float]:
    """Build a cyclic specular highlight intensity curve in ``[0.0, 1.0]``."""
    n = max(1, int(size))
    two_pi = 2.0 * math.pi
    out: list[float] = []
    for i in range(n):
        theta = (two_pi * i) / n
        lobe_main = (0.5 + 0.5 * math.cos(2.0 * theta - 0.55)) ** 3.0
        lobe_glint = (0.5 + 0.5 * math.cos(3.0 * theta + 1.15)) ** 4.0
        out.append(min(1.0, lobe_main * 0.85 + lobe_glint * 0.35))
    return out


def _rim_white_lift(depth: float) -> tuple[float, float]:
    """Return ``(base_white_lift, sheen_white_lift)`` for outer-rim depth ``d``."""
    if depth <= 0.0:
        return (0.40, 0.38)
    if depth >= _RIM_CUTOFF_DEPTH:
        return (0.0, 0.0)
    base_lift = 0.40 * math.exp(-((depth / 2.2) ** 1.6))
    sheen_lift = 0.38 * math.exp(-((depth / 3.0) ** 1.8))
    return (base_lift, sheen_lift)


def _get_premul_table(
    lut: list[tuple[int, int, int]],
    sheen: list[float],
    alpha: int,
    depth: float,
    cache: dict[tuple[int, int], tuple[bytes, ...]],
) -> tuple[bytes, ...]:
    """Return a cached premultiplied BGRA 4-byte pixel tuple per LUT entry."""
    a = max(0, min(255, int(alpha)))
    if a == 0:
        key = (0, 0)
        tbl = cache.get(key)
        if tbl is None:
            tbl = (b"\x00\x00\x00\x00",) * len(lut)
            cache[key] = tbl
        return tbl
    rim_step = 14 if depth >= _RIM_CUTOFF_DEPTH else max(0, int(round(depth * 2.0)))
    key = (a, rim_step)
    tbl = cache.get(key)
    if tbl is not None:
        return tbl
    d_eff = _RIM_CUTOFF_DEPTH if rim_step >= 14 else (rim_step * 0.5)
    base_lift, sheen_lift = _rim_white_lift(d_eff)
    scale = a / 255.0
    if base_lift <= 0.0 and sheen_lift <= 0.0:
        tbl = tuple(
            bytes((
                max(0, min(a, round(b * scale))),
                max(0, min(a, round(g * scale))),
                max(0, min(a, round(r * scale))),
                a,
            ))
            for r, g, b in lut
        )
    else:
        out: list[bytes] = []
        for (r, g, b), sh in zip(lut, sheen):
            lift = base_lift + sheen_lift * sh
            if lift > _MAX_WHITE_LIFT:
                lift = _MAX_WHITE_LIFT
            r_lit = r + (255 - r) * lift
            g_lit = g + (255 - g) * lift
            b_lit = b + (255 - b) * lift
            out.append(
                bytes((
                    max(0, min(a, round(b_lit * scale))),
                    max(0, min(a, round(g_lit * scale))),
                    max(0, min(a, round(r_lit * scale))),
                    a,
                ))
            )
        tbl = tuple(out)
    cache[key] = tbl
    return tbl


def _build_runs(indices: list[int]) -> list[tuple[int, int]]:
    """Run-length encode consecutive identical LUT indices."""
    if not indices:
        return []
    runs: list[tuple[int, int]] = []
    cur = indices[0]
    count = 1
    for idx in indices[1:]:
        if idx == cur:
            count += 1
        else:
            runs.append((cur, count))
            cur = idx
            count = 1
    runs.append((cur, count))
    return runs


def _corner_sdf_depth(
    dx: int, dy: int, radius: float, thickness: int = BORDER_THICKNESS
) -> float:
    """Inward depth for a ``t × t`` corner with full outer corner coverage.

    - Outer monitor corner ``(0, 0)`` and outer edges (``dx == 0`` or
      ``dy == 0``) always return ``0.0`` (``alpha = 255``) so rectangular PC
      monitors are covered completely into the corners.
    - Inner glow contour is subtly rounded according to ``radius`` while
      keeping exact join continuity (``d == dy`` at ``dx == t - 1`` and
      ``d == dx`` at ``dy == t - 1``).
    """
    d_sq = float(dx if dx < dy else dy)
    if radius <= 0.0 or thickness <= 1:
        return d_sq
    max_d = float(thickness - 1)
    blend = min(1.0, max(0.0, radius / max_d))
    d_arc = max(0.0, max_d - math.hypot(max_d - dx, max_d - dy))
    return (1.0 - blend) * d_sq + blend * d_arc


def _corner_local_perimeter(dx: int, dy: int, t: int) -> float:
    """Smooth clockwise perimeter offset in ``[-t, t - 1]`` around a corner."""
    ax = float((t - 1) - dx)
    ay = float((t - 1) - dy)
    if ax <= 0.0 and ay <= 0.0:
        return 0.0
    ang = math.atan2(ay, ax)  # 0 at dy=t-1 (vertical join), pi/2 at dx=t-1 (horizontal join)
    return (ang / (math.pi * 0.5)) * (2 * t - 1) - t


# ---------------------------------------------------------------------------
# Win32 bindings (64-bit safe, loaded only on Windows)
# ---------------------------------------------------------------------------

_WIN32 = sys.platform == "win32"

if _WIN32:
    # Window styles & flags
    _WS_POPUP = 0x80000000
    _WS_EX_TOPMOST = 0x00000008
    _WS_EX_TRANSPARENT = 0x00000020
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_LAYERED = 0x00080000
    _WS_EX_NOACTIVATE = 0x08000000
    _STRIP_EX_STYLE = (
        _WS_EX_LAYERED
        | _WS_EX_TRANSPARENT
        | _WS_EX_TOPMOST
        | _WS_EX_TOOLWINDOW
        | _WS_EX_NOACTIVATE
    )

    _SW_HIDE = 0
    _SW_SHOWNOACTIVATE = 4

    _HWND_TOPMOST = ctypes.c_void_p(-1)
    _SWP_NOSIZE = 0x0001
    _SWP_NOMOVE = 0x0002
    _SWP_NOACTIVATE = 0x0010
    _SWP_SHOWWINDOW = 0x0040

    _WDA_EXCLUDEFROMCAPTURE = 0x00000011
    _ERROR_CLASS_ALREADY_EXISTS = 1410

    _PM_REMOVE = 0x0001
    _BI_RGB = 0
    _DIB_RGB_COLORS = 0
    _AC_SRC_OVER = 0x00
    _AC_SRC_ALPHA = 0x01
    _ULW_ALPHA = 0x02

    _WM_NCHITTEST = 0x0084
    _HTTRANSPARENT = -1
    _WM_MOUSEACTIVATE = 0x0021
    _MA_NOACTIVATE = 3

    _SM_CXSCREEN = 0
    _SM_CYSCREEN = 1

    _WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )
    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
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

    class _RGBQUAD(ctypes.Structure):
        _fields_ = [
            ("rgbBlue", ctypes.c_ubyte),
            ("rgbGreen", ctypes.c_ubyte),
            ("rgbRed", ctypes.c_ubyte),
            ("rgbReserved", ctypes.c_ubyte),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", _BITMAPINFOHEADER),
            ("bmiColors", _RGBQUAD * 1),
        ]

    class _BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # user32 prototypes (explicit 64-bit safe argtypes/restype)
    _user32.DefWindowProcW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t

    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM

    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND

    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL

    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL

    _user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND,
        wintypes.HDC,
        ctypes.POINTER(wintypes.POINT),
        ctypes.POINTER(wintypes.SIZE),
        wintypes.HDC,
        ctypes.POINTER(wintypes.POINT),
        wintypes.COLORREF,
        ctypes.POINTER(_BLENDFUNCTION),
        wintypes.DWORD,
    ]
    _user32.UpdateLayeredWindow.restype = wintypes.BOOL

    _user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.SetWindowDisplayAffinity.restype = wintypes.BOOL

    _user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    _user32.PeekMessageW.restype = wintypes.BOOL

    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.TranslateMessage.restype = wintypes.BOOL

    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.restype = ctypes.c_ssize_t

    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.GetDC.restype = wintypes.HDC

    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.ReleaseDC.restype = ctypes.c_int

    _user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        _MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    _user32.EnumDisplayMonitors.restype = wintypes.BOOL

    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL

    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int

    # gdi32 prototypes
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleDC.restype = wintypes.HDC

    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL

    _gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    _gdi32.CreateDIBSection.restype = wintypes.HBITMAP

    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ

    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL

    # kernel32 prototypes
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == _WM_NCHITTEST:
            return _HTTRANSPARENT
        if msg == _WM_MOUSEACTIVATE:
            return _MA_NOACTIVATE
        return int(_user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    # Module-level reference prevents GC from collecting the callback thunk.
    _WNDPROC_REF = _WNDPROC(_wndproc)


def _enable_dpi_awareness() -> None:
    """Enable per-monitor DPI awareness (V2 preferred) with safe fallbacks."""
    if not _WIN32:
        return
    try:
        fn = _user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wintypes.BOOL
        if fn(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        if shcore.SetProcessDpiAwareness(2) == 0:
            return
    except Exception:
        pass
    try:
        _user32.SetProcessDPIAware.argtypes = []
        _user32.SetProcessDPIAware.restype = wintypes.BOOL
        _user32.SetProcessDPIAware()
    except Exception:
        pass


def _enumerate_monitors() -> list[tuple[int, int, int, int]]:
    """Return sorted ``(x, y, width, height)`` tuples for all monitors."""
    if not _WIN32:
        return []
    monitors: list[tuple[int, int, int, int]] = []

    def _cb(
        _hmon: int,
        _hdc: int,
        lprc: Any,
        _data: int,
    ) -> bool:
        rect = lprc.contents
        w = int(rect.right - rect.left)
        h = int(rect.bottom - rect.top)
        if w > 0 and h > 0:
            monitors.append((int(rect.left), int(rect.top), w, h))
        return True

    callback = _MONITORENUMPROC(_cb)
    try:
        _user32.EnumDisplayMonitors(None, None, callback, 0)
    except Exception:
        pass
    if not monitors:
        try:
            w = int(_user32.GetSystemMetrics(_SM_CXSCREEN))
            h = int(_user32.GetSystemMetrics(_SM_CYSCREEN))
            if w > 0 and h > 0:
                monitors.append((0, 0, w, h))
        except Exception:
            pass
    monitors.sort()
    return monitors


# ---------------------------------------------------------------------------
# Per-strip DIB window container & renderer
# ---------------------------------------------------------------------------


class _OverlayStrip:
    """Owns one edge HWND, top-down 32-bit DIB, and cyclic ``2 * period`` buffers."""

    __slots__ = (
        "edge",
        "x",
        "y",
        "width",
        "height",
        "hwnd",
        "mem_dc",
        "hbmp",
        "old_obj",
        "bits_ptr",
        "pt_dst",
        "pt_src",
        "size",
        "expected_bytes",
        "_is_horizontal",
        "_is_top",
        "_period",
        "_mon_w",
        "_mon_h",
        "_y_off",
        "_corner_w",
        "_mid_bytes",
        "_frame_buf",
        "_frame_ctypes",
        "_row_bufs",
        "_active_rows",
        "_corner_pixels",
        "_side_atlas",
    )

    def __init__(
        self,
        spec: dict[str, Any],
        mon_x: int,
        mon_y: int,
        mon_w: int,
        mon_h: int,
        lut: list[tuple[int, int, int]],
        sheen: list[float],
        rim_cache: dict[tuple[int, int], tuple[bytes, ...]],
        hinstance: int,
        screen_dc: int,
    ) -> None:
        self.edge: str = spec["edge"]
        self.x: int = spec["x"]
        self.y: int = spec["y"]
        self.width: int = max(1, int(spec["width"]))
        self.height: int = max(1, int(spec["height"]))
        self.expected_bytes: int = self.width * self.height * 4

        self.hwnd: Any = None
        self.mem_dc: Any = None
        self.hbmp: Any = None
        self.old_obj: Any = None
        self.bits_ptr: int = 0

        self.pt_dst = wintypes.POINT(self.x, self.y)
        self.pt_src = wintypes.POINT(0, 0)
        self.size = wintypes.SIZE(self.width, self.height)

        period = max(1, int(2 * mon_w + 2 * mon_h))
        self._period: int = period
        self._mon_w: int = int(mon_w)
        self._mon_h: int = int(mon_h)
        self._y_off: int = int(self.y - mon_y)
        self._is_horizontal: bool = self.edge in ("top", "bottom")
        self._is_top: bool = self.edge == "top"
        self._corner_w: int = 0
        self._mid_bytes: int = 0
        self._frame_buf: bytearray | None = None
        self._frame_ctypes: Any = None
        self._row_bufs: list[bytes] = []
        self._active_rows: list[tuple[int, memoryview]] = []
        self._corner_pixels: list[tuple[int, int, tuple[bytes, ...]]] = []
        self._side_atlas: bytes = b""

        lut_size = len(lut)
        lut_mask = lut_size - 1
        period_f = float(period)

        if self._is_horizontal:
            t = self.height
            corner_w = min(t, self.width // 2)
            mid_w = max(0, self.width - 2 * corner_w)
            self._corner_w = corner_w
            self._mid_bytes = mid_w * 4
            self._frame_buf = bytearray(self.expected_bytes)
            self._frame_ctypes = (ctypes.c_char * self.expected_bytes).from_buffer(
                self._frame_buf
            )

            base_alphas = _build_alpha_curve(t)
            if self._is_top:
                row_alphas = base_alphas
                row_depths = [float(y) for y in range(t)]
                indices = [int((s / period_f) * lut_size) & lut_mask for s in range(period)]
            else:
                row_alphas = list(reversed(base_alphas))
                row_depths = [float(t - 1 - y) for y in range(t)]
                indices = [
                    int(((period - 1 - k) / period_f) * lut_size) & lut_mask
                    for k in range(period)
                ]

            if mid_w > 0:
                runs = _build_runs(indices)
                mid_dst_base = corner_w * 4
                row_stride = self.width * 4
                for y in range(t):
                    a = row_alphas[y]
                    if a <= 0:
                        continue
                    tbl = _get_premul_table(lut, sheen, a, row_depths[y], rim_cache)
                    one_row = b"".join(tbl[idx] * rlen for idx, rlen in runs)
                    dbl = one_row + one_row
                    self._row_bufs.append(dbl)
                    self._active_rows.append((y * row_stride + mid_dst_base, memoryview(dbl)))

            # Build exact rounded-corner SDF pixels for left & right t x t corners.
            if corner_w > 0:
                radius = float(max(0, min(CORNER_RADIUS, t)))
                row_stride = self.width * 4
                corners = (
                    (0, True),
                    (self.width - corner_w, False),
                )
                corner_px: list[tuple[int, int, tuple[bytes, ...]]] = []
                for x_start, is_left in corners:
                    for v in range(t):
                        dy = v if self._is_top else (t - 1 - v)
                        row_off = v * row_stride
                        for local_u in range(corner_w):
                            u = x_start + local_u
                            dx = local_u if is_left else (self.width - 1 - u)
                            d = _corner_sdf_depth(dx, dy, radius, t)
                            if d <= -1.0:
                                continue
                            if d < 0.0:
                                aa = d + 1.0
                                alpha = round(255.0 * aa)
                                d_rim = 0.0
                            else:
                                alpha = round(_alpha_at_depth(d, t))
                                d_rim = d
                            if alpha <= 0:
                                continue
                            s_local = _corner_local_perimeter(dx, dy, t)
                            if self._is_top:
                                s_perim = s_local if is_left else (mon_w - 1.0 - s_local)
                            else:
                                s_perim = (
                                    (2.0 * mon_w + mon_h - 1.0 - s_local)
                                    if is_left
                                    else (mon_w + mon_h + s_local)
                                )
                            base_idx = int(((s_perim % period_f) / period_f) * lut_size) & lut_mask
                            tbl = _get_premul_table(lut, sheen, alpha, d_rim, rim_cache)
                            corner_px.append((row_off + u * 4, base_idx, tbl))
                self._corner_pixels = corner_px
        else:
            t = self.width
            base_alphas = _build_alpha_curve(t)
            if self.edge == "right":
                col_alphas = list(reversed(base_alphas))
                col_depths = [float(t - 1 - x) for x in range(t)]
            else:
                col_alphas = base_alphas
                col_depths = [float(x) for x in range(t)]

            col_tables = [
                _get_premul_table(lut, sheen, a, d, rim_cache)
                for a, d in zip(col_alphas, col_depths)
            ]
            side_lut_rows = [
                b"".join(tbl[idx] for tbl in col_tables)
                for idx in range(lut_size)
            ]
            if self.edge == "right":
                one_period = b"".join(
                    side_lut_rows[int((s / period_f) * lut_size) & lut_mask]
                    for s in range(period)
                )
            else:
                one_period = b"".join(
                    side_lut_rows[int(((period - 1 - k) / period_f) * lut_size) & lut_mask]
                    for k in range(period)
                )
            self._side_atlas = one_period + one_period

        hwnd = _user32.CreateWindowExW(
            _STRIP_EX_STYLE,
            _CLASS_NAME,
            "GeminiOverlay",
            _WS_POPUP,
            self.x,
            self.y,
            self.width,
            self.height,
            None,
            None,
            hinstance,
            None,
        )
        if not hwnd:
            raise OSError("CreateWindowExW failed for overlay strip")
        self.hwnd = hwnd

        # Exclude from screen captures / screenshots (ignore gracefully on older builds).
        try:
            _user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass

        mem_dc = _gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            self.destroy()
            raise OSError("CreateCompatibleDC failed for overlay strip")
        self.mem_dc = mem_dc

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self.width
        bmi.bmiHeader.biHeight = -self.height  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bmi.bmiHeader.biSizeImage = self.expected_bytes

        ppv_bits = ctypes.c_void_p()
        hbmp = _gdi32.CreateDIBSection(
            screen_dc,
            ctypes.byref(bmi),
            _DIB_RGB_COLORS,
            ctypes.byref(ppv_bits),
            None,
            0,
        )
        if not hbmp or not ppv_bits.value:
            if hbmp:
                _gdi32.DeleteObject(hbmp)
            self.destroy()
            raise OSError("CreateDIBSection failed for overlay strip")

        self.hbmp = hbmp
        self.bits_ptr = int(ppv_bits.value)
        self.old_obj = _gdi32.SelectObject(mem_dc, hbmp)

    def render_and_update(self, phase: float, blend: Any) -> None:
        """Write one premultiplied BGRA frame into the DIB and blit it."""
        if not self.hwnd or not self.mem_dc or not self.bits_ptr:
            return
        period = self._period
        phase_px = int(phase * period) % period
        if self._is_horizontal:
            frame_buf = self._frame_buf
            if frame_buf is None or self._frame_ctypes is None:
                return
            mid_bytes = self._mid_bytes
            if mid_bytes > 0 and self._active_rows:
                start_px = (
                    (self._corner_w - phase_px) % period
                    if self._is_top
                    else (self._mon_h + self._corner_w + phase_px) % period
                )
                src_start = start_px * 4
                src_end = src_start + mid_bytes
                for dst_off, rview in self._active_rows:
                    frame_buf[dst_off : dst_off + mid_bytes] = rview[src_start:src_end]
            corner_pixels = self._corner_pixels
            if corner_pixels:
                phase_lut = int(phase * _LUT_SIZE) & _LUT_MASK
                mask = _LUT_MASK
                for off, bidx, tbl in corner_pixels:
                    frame_buf[off : off + 4] = tbl[(bidx - phase_lut) & mask]
            ctypes.memmove(self.bits_ptr, self._frame_ctypes, self.expected_bytes)
        else:
            row_bytes = self.width * 4
            start_row = (
                (self._mon_w + self._y_off - phase_px) % period
                if self.edge == "right"
                else (self._y_off + phase_px) % period
            )
            src_start = start_row * row_bytes
            buf = self._side_atlas[src_start : src_start + self.expected_bytes]
            if len(buf) == self.expected_bytes:
                ctypes.memmove(self.bits_ptr, buf, self.expected_bytes)
        _user32.UpdateLayeredWindow(
            self.hwnd,
            None,
            ctypes.byref(self.pt_dst),
            ctypes.byref(self.size),
            self.mem_dc,
            ctypes.byref(self.pt_src),
            0,
            ctypes.byref(blend),
            _ULW_ALPHA,
        )

    def show(self) -> None:
        if not self.hwnd:
            return
        _user32.ShowWindow(self.hwnd, _SW_SHOWNOACTIVATE)
        _user32.SetWindowPos(
            self.hwnd,
            _HWND_TOPMOST,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
        )

    def ensure_topmost(self) -> None:
        if not self.hwnd:
            return
        _user32.SetWindowPos(
            self.hwnd,
            _HWND_TOPMOST,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
        )

    def hide(self) -> None:
        if self.hwnd:
            _user32.ShowWindow(self.hwnd, _SW_HIDE)

    def destroy(self) -> None:
        self._frame_ctypes = None
        self._frame_buf = None
        self._active_rows = []
        self._row_bufs = []
        self._corner_pixels = []
        self._side_atlas = b""
        if self.mem_dc:
            if self.old_obj:
                try:
                    _gdi32.SelectObject(self.mem_dc, self.old_obj)
                except Exception:
                    pass
                self.old_obj = None
            if self.hbmp:
                try:
                    _gdi32.DeleteObject(self.hbmp)
                except Exception:
                    pass
                self.hbmp = None
            try:
                _gdi32.DeleteDC(self.mem_dc)
            except Exception:
                pass
            self.mem_dc = None
        elif self.hbmp:
            try:
                _gdi32.DeleteObject(self.hbmp)
            except Exception:
                pass
            self.hbmp = None
        self.bits_ptr = 0
        if self.hwnd:
            try:
                _user32.DestroyWindow(self.hwnd)
            except Exception:
                pass
            self.hwnd = None


def _register_window_class(hinstance: int) -> None:
    """Register the overlay strip window class idempotently."""
    wc = _WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    wc.lpfnWndProc = _WNDPROC_REF
    wc.hInstance = hinstance
    wc.lpszClassName = _CLASS_NAME
    atom = _user32.RegisterClassExW(ctypes.byref(wc))
    if not atom:
        err = ctypes.get_last_error()
        if err != _ERROR_CLASS_ALREADY_EXISTS:
            raise OSError(f"RegisterClassExW failed with error {err}")


def _pump_messages() -> None:
    """Drain pending Win32 messages so Windows keeps the windows responsive."""
    msg = wintypes.MSG()
    while _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, _PM_REMOVE):
        _user32.TranslateMessage(ctypes.byref(msg))
        _user32.DispatchMessageW(ctypes.byref(msg))


def _destroy_strips(strips: list[_OverlayStrip]) -> None:
    for strip in strips:
        strip.destroy()
    strips.clear()


def _create_strips_for_monitors(
    monitors: list[tuple[int, int, int, int]],
    lut: list[tuple[int, int, int]],
    sheen: list[float],
    rim_cache: dict[tuple[int, int], tuple[bytes, ...]],
    hinstance: int,
) -> list[_OverlayStrip]:
    strips: list[_OverlayStrip] = []
    screen_dc = _user32.GetDC(None)
    if not screen_dc:
        return strips
    try:
        for mx, my, mw, mh in monitors:
            for spec in compute_monitor_strips(mx, my, mw, mh, BORDER_THICKNESS):
                try:
                    strips.append(
                        _OverlayStrip(
                            spec,
                            mx,
                            my,
                            mw,
                            mh,
                            lut,
                            sheen,
                            rim_cache,
                            hinstance,
                            screen_dc,
                        )
                    )
                except Exception:
                    continue
    finally:
        _user32.ReleaseDC(None, screen_dc)
    return strips


# ---------------------------------------------------------------------------
# Overlay lifecycle manager & singleton
# ---------------------------------------------------------------------------


class GeminiOverlayManager:
    """Thread-safe controller for the multi-monitor Gemini border overlay."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._active = False
        self._indefinite = False
        self._deadline = 0.0
        self._visible = False
        self._monitor_count = 0
        self._stop = False
        self._thread: threading.Thread | None = None

        self_ref = weakref.ref(self)

        def _cleanup() -> None:
            mgr = self_ref()
            if mgr is not None:
                mgr.shutdown()

        atexit.register(_cleanup)

    def is_enabled(self) -> bool:
        """Return ``True`` unless ``PC_CONTROL_OVERLAY`` is set to ``"0"``."""
        return os.environ.get("PC_CONTROL_OVERLAY", "1") != "0"

    def _status_unlocked(self, now: float | None = None) -> dict[str, Any]:
        enabled = self.is_enabled()
        active = False
        remaining = 0.0
        if enabled and self._active:
            if self._indefinite:
                active = True
                remaining = 0.0
            else:
                cur = time.monotonic() if now is None else now
                rem = self._deadline - cur
                if rem > 0.0:
                    active = True
                    remaining = round(rem, 2)
        return {
            "enabled": enabled,
            "visible": bool(self._visible),
            "active": active,
            "monitors": int(self._monitor_count),
            "remaining_seconds": remaining,
        }

    def _ensure_thread_unlocked(self) -> None:
        if not _WIN32:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        t = threading.Thread(
            target=self._run,
            name="GeminiOverlayThread",
            daemon=True,
        )
        self._thread = t
        t.start()

    def pulse(self, duration: float = 3.5) -> dict[str, Any]:
        """Activate or extend the overlay glow for ``duration`` seconds."""
        if not self.is_enabled():
            return self.status()
        dur = _clamp_duration(duration)
        with self._lock:
            now = time.monotonic()
            target = now + dur
            if not (self._active and self._indefinite):
                current = self._deadline if self._active else 0.0
                self._deadline = max(current, target)
                self._indefinite = False
                self._active = True
            self._stop = False
            self._ensure_thread_unlocked()
            self._wake.set()
            return self._status_unlocked(now)

    def show(self, duration: float | None = None) -> dict[str, Any]:
        """Show the overlay indefinitely (``duration=None``) or for a duration."""
        if not self.is_enabled():
            return self.status()
        dur = None if duration is None else _clamp_duration(duration)
        with self._lock:
            now = time.monotonic()
            if dur is None:
                self._indefinite = True
                self._deadline = 0.0
            else:
                self._indefinite = False
                self._deadline = now + dur
            self._active = True
            self._stop = False
            self._ensure_thread_unlocked()
            self._wake.set()
            return self._status_unlocked(now)

    def hide(self) -> dict[str, Any]:
        """Clear the active state so the overlay fades out smoothly."""
        with self._lock:
            self._active = False
            self._indefinite = False
            self._deadline = 0.0
            self._wake.set()
            return self._status_unlocked()

    def status(self) -> dict[str, Any]:
        """Return a snapshot of the overlay state."""
        with self._lock:
            return self._status_unlocked()

    def shutdown(self) -> None:
        """Stop the background thread and destroy all overlay Win32 resources."""
        with self._lock:
            self._stop = True
            self._active = False
            self._indefinite = False
            self._deadline = 0.0
            thread = self._thread
            self._wake.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
                self._visible = False
                self._monitor_count = 0

    def _run(self) -> None:
        if not _WIN32:
            return
        _enable_dpi_awareness()
        hinstance = int(_kernel32.GetModuleHandleW(None) or 0)
        try:
            _register_window_class(hinstance)
        except Exception:
            with self._lock:
                self._visible = False
                self._monitor_count = 0
            return

        lut = build_gradient_lut(_LUT_SIZE)
        sheen = _build_sheen_profile(_LUT_SIZE)
        rim_cache: dict[tuple[int, int], tuple[bytes, ...]] = {}
        strips: list[_OverlayStrip] = []
        monitor_sig: tuple[tuple[int, int, int, int], ...] = ()
        blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, 0, _AC_SRC_ALPHA)

        master_alpha = 0.0
        bloom_progress = 0.0
        was_want_visible = False
        shown = False
        phase = 0.0
        last_time = time.monotonic()
        last_topmost = 0.0

        try:
            while True:
                frame_start = time.monotonic()
                with self._lock:
                    stop = self._stop
                    enabled = self.is_enabled()
                    if self._active and not self._indefinite and frame_start >= self._deadline:
                        self._active = False
                        self._deadline = 0.0
                    want_visible = bool(self._active and enabled and not stop)

                if stop:
                    break

                if not enabled and shown:
                    for strip in strips:
                        strip.hide()
                    shown = False
                    master_alpha = 0.0
                    bloom_progress = 0.0
                    was_want_visible = False
                    with self._lock:
                        self._visible = False

                if not want_visible and master_alpha <= 0.0:
                    if shown:
                        for strip in strips:
                            strip.hide()
                        shown = False
                        with self._lock:
                            self._visible = False
                    self._wake.wait()
                    self._wake.clear()
                    last_time = time.monotonic()
                    continue

                if not shown:
                    monitors = _enumerate_monitors()
                    new_sig = tuple(monitors)
                    if new_sig != monitor_sig or not strips:
                        _destroy_strips(strips)
                        strips = _create_strips_for_monitors(
                            monitors, lut, sheen, rim_cache, hinstance
                        )
                        monitor_sig = new_sig
                        with self._lock:
                            self._monitor_count = len(monitors)
                    if strips:
                        for strip in strips:
                            strip.show()
                        shown = True
                        last_topmost = frame_start
                        with self._lock:
                            self._visible = True
                    else:
                        # No usable monitors; pause until next wake signal.
                        master_alpha = 0.0
                        with self._lock:
                            self._visible = False
                        self._wake.wait(timeout=0.5)
                        self._wake.clear()
                        last_time = time.monotonic()
                        continue

                dt = max(0.0, min(0.1, frame_start - last_time))
                last_time = frame_start

                if want_visible:
                    if not was_want_visible:
                        if master_alpha <= 0.0:
                            bloom_progress = 0.0
                        else:
                            norm = min(1.0, master_alpha / 255.0)
                            bloom_progress = max(
                                0.0, min(1.0, 1.0 - (1.0 - norm) ** (1.0 / 3.0))
                            )
                    bloom_progress = min(1.0, bloom_progress + dt / _FADE_IN_SECONDS)
                    ease_out = 1.0 - (1.0 - bloom_progress) ** 3
                    master_alpha = max(1.0, min(255.0, ease_out * 255.0))
                    surge = (
                        1.0 + 0.18 * math.sin(math.pi * bloom_progress)
                        if bloom_progress < 1.0
                        else 1.0
                    )
                else:
                    bloom_progress = 0.0
                    master_alpha = max(
                        0.0,
                        master_alpha - (255.0 / _FADE_OUT_SECONDS) * dt,
                    )
                    surge = 1.0
                was_want_visible = want_visible

                phase = (phase + dt * _FLOW_SPEED) % 1.0

                if master_alpha > 0.0:
                    breath = 0.94 + 0.06 * math.sin(frame_start * 2.2)
                    if want_visible:
                        display_alpha = master_alpha * surge
                    else:
                        fade_ratio = max(0.0, min(1.0, master_alpha / 255.0))
                        display_alpha = 255.0 * (
                            fade_ratio * fade_ratio * (3.0 - 2.0 * fade_ratio)
                        )
                    effective_alpha = max(0, min(255, round(display_alpha * breath)))
                    blend.SourceConstantAlpha = effective_alpha
                    for strip in strips:
                        strip.render_and_update(phase, blend)
                    if frame_start - last_topmost >= _TOPMOST_REFRESH_INTERVAL:
                        for strip in strips:
                            strip.ensure_topmost()
                        last_topmost = frame_start
                elif not want_visible:
                    for strip in strips:
                        strip.hide()
                    shown = False
                    with self._lock:
                        self._visible = False

                _pump_messages()

                elapsed = time.monotonic() - frame_start
                sleep_time = max(0.0, _FRAME_INTERVAL - elapsed)
                if sleep_time > 0.0:
                    if self._wake.wait(timeout=sleep_time):
                        self._wake.clear()
        finally:
            _destroy_strips(strips)
            with self._lock:
                self._visible = False
                self._monitor_count = 0


_OVERLAY_LOCK = threading.Lock()
_OVERLAY_SINGLETON: GeminiOverlayManager | None = None


def get_overlay() -> GeminiOverlayManager:
    """Return the process-wide lazy ``GeminiOverlayManager`` singleton."""
    global _OVERLAY_SINGLETON
    if _OVERLAY_SINGLETON is None:
        with _OVERLAY_LOCK:
            if _OVERLAY_SINGLETON is None:
                _OVERLAY_SINGLETON = GeminiOverlayManager()
    return _OVERLAY_SINGLETON


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Preview the animated Gemini screen border overlay."
    )
    parser.add_argument(
        "--demo",
        nargs="?",
        const=3.5,
        default=3.5,
        type=float,
        metavar="SECONDS",
        help="Pulse the overlay for SECONDS (default: 3.5).",
    )
    args = parser.parse_args()
    ov = get_overlay()
    ov.pulse(args.demo)
    time.sleep(args.demo + 0.65)
    ov.shutdown()
