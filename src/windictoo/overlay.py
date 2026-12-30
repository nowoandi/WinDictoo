"""The small status pill at the bottom of the screen.

Drawn as one picture with real transparency (a layered window) rather than put
together from tk widgets: only that gives a borderless window smooth edges and
a soft shadow. Andrey, 27.12.2026: «можно заняться вот этим нижним окошком,
его чуть уже сделать и более таким стильным».

`draw()` turns a View into the picture and needs no window, so the looks can
be checked without a screen; Overlay puts it there and reacts to the mouse.
"""

from __future__ import annotations

import collections
import ctypes
import logging
import math
import tkinter as tk
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from . import theme
from .app import State

log = logging.getLogger(__name__)

# All measures are for 100 % display scaling.
HEIGHT = 40
MIN_WIDTH = 176
MAX_TEXT = 300  # a message longer than this goes on in the next line
SHADOW = 10  # room around the pill for it
BARS = 13
_BAR, _BAR_GAP, _BAR_HEIGHT = 2, 2, 18
_SUPERSAMPLE = 3

_FONTS = Path("C:/Windows/Fonts")
# Segoe UI covers every interface language but Chinese.
_LABEL_FONTS = ("seguisb.ttf", "segoeui.ttf")
_TEXT_FONTS = ("segoeui.ttf",)
_CHINESE_FONTS = ("msyh.ttc", "simsun.ttc")


@dataclass
class View:
    """What the pill shows."""

    state: State = State.IDLE
    label: str = ""
    message: str = ""
    loading: bool = False  # the model is being loaded or downloaded
    hover: bool = False
    turn: int = 0  # degrees, for the arc shown while something is worked on
    levels: list[float] = field(default_factory=lambda: [0.0] * BARS)


@dataclass
class Picture:
    image: Image.Image  # RGBA, with SHADOW around the pill
    button: tuple[float, float, float] | None  # x, y, radius of the stop button


_font_cache: dict[tuple, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _font(names: tuple[str, ...], size: float, text: str = ""):
    if any("\u2e80" <= ch <= "\u9fff" for ch in text):
        names = _CHINESE_FONTS
    key = (names, round(size))
    if key not in _font_cache:
        for name in names:
            try:
                _font_cache[key] = ImageFont.truetype(str(_FONTS / name), round(size))
                break
            except OSError:
                continue
        else:
            _font_cache[key] = ImageFont.load_default(round(size))
    return _font_cache[key]


def _wrap(text: str, font, width: float) -> list[str]:
    lines: list[str] = []
    for word in text.split():
        if lines and font.getlength(f"{lines[-1]} {word}") <= width:
            lines[-1] += f" {word}"
            continue
        lines.append("")
        for ch in word:  # Chinese has no spaces to break at
            if font.getlength(lines[-1] + ch) > width:
                lines.append("")
            lines[-1] += ch
    return lines


def _rgba(color: str, strength: float = 1.0) -> tuple[int, int, int, int]:
    """`color`, or a paler shade of it as it would look on the pill."""
    def channels(c: str) -> list[int]:
        return [int(c[i:i + 2], 16) for i in (1, 3, 5)]

    return (*(round(a * strength + b * (1 - strength))
              for a, b in zip(channels(color), channels(theme.CARD))), 255)


def draw(view: View, scale: float = 1.0) -> Picture:
    s = scale
    recording = view.state is State.RECORDING
    color = theme.STATE_COLOR.get(view.state, theme.ACCENT)
    label_font = _font(_LABEL_FONTS, 13 * s, view.label)
    text_font = _font(_TEXT_FONTS, 12 * s, view.message)
    key_font = _font(_TEXT_FONTS, 10 * s)

    lines = _wrap(view.message, text_font, MAX_TEXT * s)
    text_x = 40 * s
    mark_x = 21 * s
    line_height = 16 * s
    label_width = label_font.getlength(view.label)
    key_width = key_font.getlength("Esc") + 10 * s if recording else 0
    bars_width = (BARS * (_BAR + _BAR_GAP) - _BAR_GAP) * s if recording else 0
    right = (key_width + 10 * s + bars_width + 12 * s + 24 * s) if recording else 0
    width = max(MIN_WIDTH * s, text_x + label_width + 10 * s + right + 6 * s,
                text_x + max((text_font.getlength(line) for line in lines), default=0) + 18 * s)
    height = HEIGHT * s + (len(lines) * line_height + 2 * s if lines else 0)
    w, h, pad = round(width), round(height), round(SHADOW * s)

    # Shapes are drawn larger and scaled down for smooth edges, text is not:
    # its own smoothing is better.
    k = _SUPERSAMPLE
    shapes = Image.new("RGBA", (w * k, h * k))
    d = ImageDraw.Draw(shapes)
    radius = HEIGHT * s / 2 * k
    # The whole pill takes the colour of its state: a dot and a thin edge alone
    # went unnoticed (Andrey, 30.12.2026: «я не вижу, где распознавание идёт»).
    d.rounded_rectangle([0, 0, w * k - 1, h * k - 1], radius, fill=_rgba(color, 0.16),
                        outline=_rgba(color), width=max(1, round(2 * s * k)))
    mid = HEIGHT * s / 2

    def circle(x: float, y: float, r: float, **kw) -> None:
        d.ellipse([(x - r) * k, (y - r) * k, (x + r) * k, (y + r) * k], **kw)

    working = view.loading or view.state in (State.TRANSCRIBING, State.REFINING, State.INSERTING)
    if working:
        r = 10 * s
        circle(mark_x, mid, r, outline=_rgba(color, 0.35), width=round(3 * s * k))
        d.arc([(mark_x - r) * k, (mid - r) * k, (mark_x + r) * k, (mid + r) * k],
              view.turn, view.turn + 110, fill=_rgba(color), width=round(3 * s * k))
    elif view.state is State.DONE:
        circle(mark_x, mid, 10 * s, fill=_rgba(color))
        d.line([((mark_x + dx * s) * k, (mid + dy * s) * k)
                for dx, dy in ((-4.5, 0.25), (-1.25, 3.5), (4.5, -3.25))],
               fill=_rgba(theme.CARD), width=round(2.25 * s * k), joint="curve")
    else:
        # While recording the dot breathes with the voice.
        loud = view.levels[-1] if recording else 0.0
        if loud > 0.02:
            circle(mark_x, mid, (8 + 5 * min(1.0, loud)) * s, fill=_rgba(color, 0.4))
        circle(mark_x, mid, 7.5 * s, fill=_rgba(color))

    button = None
    if recording:
        bx = w - 18 * s
        button = (pad + bx, pad + mid, 12 * s)
        circle(bx, mid, 12 * s, fill=_rgba(theme.ACCENT_HOVER if view.hover else theme.ACCENT))
        q = 3.75 * s
        d.rounded_rectangle([(bx - q) * k, (mid - q) * k, (bx + q) * k, (mid + q) * k],
                            1.5 * s * k, fill=_rgba(theme.ON_ACCENT))
        x = bx - 12 * s - 12 * s - bars_width
        for level in view.levels[-BARS:]:
            half = max(_BAR, _BAR_HEIGHT * min(1.0, level)) * s / 2
            d.rounded_rectangle(
                [x * k, (mid - half) * k, (x + _BAR * s) * k, (mid + half) * k], _BAR * s / 2 * k,
                fill=_rgba(theme.ACCENT if level > 0.02 else theme.MUTED, 1.0 if level > 0.02 else 0.5))
            x += (_BAR + _BAR_GAP) * s
        kx = text_x + label_width + 10 * s
        d.rounded_rectangle([kx * k, (mid - 8 * s) * k, (kx + key_width) * k, (mid + 8 * s) * k],
                            4 * s * k, outline=_rgba(theme.MUTED, 0.6), width=round(s * k))
    pill = shapes.resize((w, h), Image.LANCZOS)
    t = ImageDraw.Draw(pill)
    t.text((text_x, mid), view.label, font=label_font, fill=_rgba(theme.TEXT), anchor="lm")
    if recording:
        t.text((kx + key_width / 2, mid), "Esc", font=key_font, fill=_rgba(theme.MUTED), anchor="mm")
    for i, line in enumerate(lines):
        t.text((text_x, (HEIGHT - 6) * s + (i + 0.5) * line_height), line, font=text_font,
               fill=_rgba(theme.MUTED), anchor="lm")

    image = Image.new("RGBA", (w + 2 * pad, h + 2 * pad))
    shadow = Image.new("L", image.size)
    ImageDraw.Draw(shadow).rounded_rectangle(
        [pad, pad + 2 * s, pad + w - 1, pad + h - 1 + 2 * s], HEIGHT * s / 2, fill=110)
    image.putalpha(shadow.filter(ImageFilter.GaussianBlur(3.5 * s)))
    image.alpha_composite(pill, (pad, pad))
    return Picture(image, button)


# ------------------------------------------------------------------- on screen

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

_GWL_EXSTYLE = -20
_WS_EX = 0x00080000 | 0x08000000 | 0x00000080  # layered, never active, no taskbar
_SW_HIDE, _SW_SHOWNOACTIVATE = 0, 4
_HWND_TOPMOST = -1
_SWP_NOSIZE_NOMOVE_NOACTIVATE = 0x0001 | 0x0002 | 0x0010
_ULW_ALPHA = 2


class _BlendFunction(ctypes.Structure):
    _fields_ = [("op", ctypes.c_ubyte), ("flags", ctypes.c_ubyte),
                ("alpha", ctypes.c_ubyte), ("format", ctypes.c_ubyte)]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
                ("planes", wintypes.WORD), ("bits", wintypes.WORD), ("rest", wintypes.DWORD * 6)]


_user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetAncestor.restype = wintypes.HWND
_user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
_user32.GetDpiForSystem.restype = wintypes.UINT
_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC
_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT), ctypes.POINTER(wintypes.SIZE),
    wintypes.HDC, ctypes.POINTER(wintypes.POINT), wintypes.DWORD,
    ctypes.POINTER(_BlendFunction), wintypes.DWORD]
_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC
_gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
                                    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
_gdi32.CreateDIBSection.restype = wintypes.HBITMAP
_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ
_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteDC.argtypes = [wintypes.HDC]


def _put_on_screen(hwnd: int, image: Image.Image, x: int, y: int) -> None:
    pixels = np.asarray(image, dtype=np.uint16)
    alpha = pixels[..., 3:]
    # Windows wants blue first and the colours already multiplied by alpha.
    bgra = np.concatenate([pixels[..., 2::-1] * alpha // 255, alpha], axis=2).astype(np.uint8)
    w, h = image.size
    info = _BitmapInfo(ctypes.sizeof(_BitmapInfo), w, -h, 1, 32)
    screen = _user32.GetDC(None)
    memory = _gdi32.CreateCompatibleDC(screen)
    bits = ctypes.c_void_p()
    bitmap = _gdi32.CreateDIBSection(memory, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
    try:
        if not bitmap:
            return
        ctypes.memmove(bits, bgra.tobytes(), w * h * 4)
        before = _gdi32.SelectObject(memory, bitmap)
        blend = _BlendFunction(0, 0, 255, 1)
        _user32.UpdateLayeredWindow(
            hwnd, screen, ctypes.byref(wintypes.POINT(x, y)), ctypes.byref(wintypes.SIZE(w, h)),
            memory, ctypes.byref(wintypes.POINT(0, 0)), 0, ctypes.byref(blend), _ULW_ALPHA)
        _gdi32.SelectObject(memory, before)
    finally:
        if bitmap:
            _gdi32.DeleteObject(bitmap)
        _gdi32.DeleteDC(memory)
        _user32.ReleaseDC(None, screen)


class Overlay:
    def __init__(self, root: tk.Misc, on_stop: Callable[[], None]) -> None:
        self._on_stop = on_stop
        self._view = View()
        self._levels: collections.deque[float] = collections.deque([0.0] * BARS, maxlen=BARS)
        self._visible = False
        self._button: tuple[float, float, float] | None = None
        self._size = (0, 0)
        # Where the user dragged it to, as the middle of its lower edge.
        self._place: tuple[int, int] | None = None
        self._drag: tuple[int, int] | None = None
        self._ticking = False
        self._win = tk.Toplevel(root)
        self._win.overrideredirect(True)
        self._win.geometry("1x1+0+0")
        self._win.update_idletasks()
        self._hwnd = _user32.GetAncestor(self._win.winfo_id(), 2) or self._win.winfo_id()
        style = _user32.GetWindowLongW(self._hwnd, _GWL_EXSTYLE)
        _user32.ShowWindow(self._hwnd, _SW_HIDE)
        _user32.SetWindowLongW(self._hwnd, _GWL_EXSTYLE, style | _WS_EX)
        self._win.bind("<Button-1>", self._press)
        self._win.bind("<B1-Motion>", self._move)
        self._win.bind("<ButtonRelease-1>", lambda e: setattr(self, "_drag", None))
        self._win.bind("<Motion>", lambda e: self._set_hover(self._on_button(e)))
        self._win.bind("<Leave>", lambda e: self._set_hover(False))

    def show(self, state: State, label: str, message: str = "", loading: bool = False) -> None:
        if state is State.RECORDING and self._view.state is not State.RECORDING:
            self._levels.extend([0.0] * BARS)
        self._view = View(state, label, message, loading, self._view.hover, self._view.turn)
        self._paint()
        if not self._visible:
            self._visible = True
            _user32.ShowWindow(self._hwnd, _SW_SHOWNOACTIVATE)
        # In front of everything, and again with every state: Windows takes
        # "topmost" only from this call. 1.10.0 set it as a window style
        # instead, which does nothing, and the pill stayed behind whatever
        # window was being dictated into.
        _user32.SetWindowPos(self._hwnd, _HWND_TOPMOST, 0, 0, 0, 0, _SWP_NOSIZE_NOMOVE_NOACTIVATE)
        if not self._ticking:
            self._ticking = True
            self._tick()

    def set_message(self, text: str) -> None:
        """How far the download has got, while that is what is being waited for."""
        if self._visible and self._view.loading:
            self._view.message = text
            self._paint()

    def hide(self) -> None:
        self._visible = False
        self._view.state = State.IDLE
        _user32.ShowWindow(self._hwnd, _SW_HIDE)

    def destroy(self) -> None:
        self._visible = False
        self._win.destroy()

    def set_level(self, level: float) -> None:
        self._levels.append(level)
        if self._visible:
            self._paint()

    def _tick(self) -> None:
        """Turns the arc while something is being worked on."""
        working = self._view.loading or self._view.state in (
            State.TRANSCRIBING, State.REFINING, State.INSERTING)
        if not self._visible or not working:
            self._ticking = False
            return
        self._view.turn = (self._view.turn + 30) % 360
        self._paint()
        self._win.after(60, self._tick)

    def _paint(self) -> None:
        scale = _user32.GetDpiForSystem() / 96
        self._view.levels = list(self._levels)
        picture = draw(self._view, scale)
        self._button = picture.button
        self._size = w, h = picture.image.size
        x, y = self._place or self._default_place(scale)
        _put_on_screen(self._hwnd, picture.image, x - w // 2, y - h)

    @staticmethod
    def _default_place(scale: float) -> tuple[int, int]:
        """The middle of the primary screen, just above the taskbar."""
        work = wintypes.RECT()
        _user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work), 0)  # SPI_GETWORKAREA
        return (work.left + work.right) // 2, work.bottom - round((12 - SHADOW) * scale)

    # ------------------------------------------------------------------ mouse

    def _on_button(self, event) -> bool:
        if self._button is None:
            return False
        x, y, r = self._button
        left, top = self._corner()
        return math.hypot(event.x_root - left - x, event.y_root - top - y) <= r + 2

    def _corner(self) -> tuple[int, int]:
        rect = wintypes.RECT()
        _user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
        return rect.left, rect.top

    def _set_hover(self, hover: bool) -> None:
        if hover != self._view.hover:
            self._view.hover = hover
            self._win.configure(cursor="hand2" if hover else "")
            if self._visible:
                self._paint()

    def _press(self, event) -> None:
        if self._on_button(event):
            self._on_stop()
            return
        left, top = self._corner()
        w, h = self._size
        self._drag = (left + w // 2 - event.x_root, top + h - event.y_root)

    def _move(self, event) -> None:
        if self._drag is None:
            return
        self._place = (event.x_root + self._drag[0], event.y_root + self._drag[1])
        self._paint()
