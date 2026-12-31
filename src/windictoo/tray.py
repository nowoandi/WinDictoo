"""System-tray presence: a coloured mic dot reflecting the session state."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

import pystray
from PIL import Image, ImageDraw

from . import i18n
from .app import Dictation, State

log = logging.getLogger(__name__)

# Windows caps a tray tooltip at 128 UTF-16 units including the terminating
# null (NOTIFYICONDATA.szTip), and pystray raises instead of truncating. The
# 1.8.10 messages that name the microphone ran past it - 131 units for the
# Realtek headset input on 05.10.2026 - and the tooltip stopped updating.
_TIP_MAX = 127


def fit_tooltip(text: str) -> str:
    """`text`, shortened with an ellipsis to what a tray tooltip can hold."""
    def units(s: str) -> int:
        return len(s.encode("utf-16-le")) // 2

    if units(text) <= _TIP_MAX:
        return text
    cut = text[:_TIP_MAX - 1]
    while units(cut + "…") > _TIP_MAX:
        cut = cut[:-1]
    return cut.rstrip() + "…"

_COLORS: dict[State, tuple[int, int, int]] = {
    State.IDLE: (120, 120, 130),
    State.RECORDING: (220, 60, 60),
    State.TRANSCRIBING: (70, 130, 220),
    State.REFINING: (150, 90, 210),
    State.INSERTING: (70, 130, 220),
    State.DONE: (70, 180, 90),
    State.CANCELLED: (120, 120, 130),
    State.ERROR: (230, 150, 40),
}


def _icon(state: State) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = _COLORS.get(state, (120, 120, 130))
    d.rounded_rectangle([24, 10, 40, 40], radius=8, fill=c)
    d.arc([16, 26, 48, 50], start=0, end=180, fill=c, width=5)
    d.line([32, 48, 32, 56], fill=c, width=5)
    d.line([22, 56, 42, 56], fill=c, width=5)
    return img


class Tray:
    def __init__(
        self,
        dictation: Dictation,
        on_show: Callable[[], None],
        on_settings: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self.dictation = dictation
        self.icon = pystray.Icon(
            "windictoo",
            _icon(State.IDLE),
            f"WinDictoo — {i18n.tray_label(State.IDLE)}",
            menu=pystray.Menu(
                pystray.MenuItem(lambda _: i18n.t("tray.open"), lambda: on_show(), default=True),
                pystray.MenuItem(lambda _: i18n.t("tray.status", label=i18n.tray_label(self.dictation.state)),
                                 None, enabled=False),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(lambda _: i18n.t("tray.cancel_dictation"), lambda: self.dictation.cancel()),
                pystray.MenuItem(lambda _: i18n.t("tray.settings"), lambda: on_settings()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(lambda _: i18n.t("tray.quit"), lambda: on_quit()),
            ),
        )
        # The icon is drawn by a thread of its own, see _on_state.
        self._changed = threading.Event()
        threading.Thread(target=self._keep_up, name="tray-icon", daemon=True).start()
        # Chain into any GUI state handler set later without clobbering it.
        self._prev = dictation.on_state_change
        dictation.on_state_change = self._on_state

    def _on_state(self, state: State) -> None:
        """Pass the state on, and never wait for the icon here: pystray writes
        an .ico file for every change, and on 31.12.2026 Windows let that stand
        for 10 to 60 s. All that time the pill said "recognising", although the
        text had long been typed."""
        if self._prev is not None:
            try:
                self._prev(state)
            except Exception:  # noqa: BLE001
                log.exception("chained state handler failed")
        self._changed.set()

    def _keep_up(self) -> None:
        while True:
            self._changed.wait()
            self._changed.clear()
            # What is true now, not every step missed while the icon was stuck.
            self._draw(self.dictation.state)

    def _draw(self, state: State) -> None:
        try:
            self.icon.icon = _icon(state)
            label = i18n.tray_label(state)
            msg = self.dictation.message
            self.icon.title = fit_tooltip(f"WinDictoo — {label}" + (f": {msg}" if msg else ""))
        except Exception:  # noqa: BLE001
            log.exception("tray update failed")
