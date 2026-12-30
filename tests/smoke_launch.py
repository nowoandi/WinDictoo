"""Headless launch smoke test: wire everything up the way __main__ does,
drive one dictation session through the real Dictation class via the sink
(so no other app is touched), and confirm the tray icon + hotkey listener
build and tear down cleanly. Run: uv run python tests/smoke_launch.py
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

from windictoo.app import Dictation, State
from windictoo.config import Config
from windictoo.hotkey import HotkeyListener
from windictoo.transcribe import Transcriber

PHRASE = "Проверка запуска приложения"


def synth(text: str, out: Path) -> bool:
    ps = f"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$v = $s.GetInstalledVoices() | Where-Object {{ $_.VoiceInfo.Culture.Name -like "*RU*" }} | Select-Object -First 1
if ($null -eq $v) {{ Write-Output "NOVOICE"; exit 0 }}
$s.SelectVoice($v.VoiceInfo.Name)
$s.SetOutputToWaveFile("{out.as_posix()}")
$s.Speak("{text}")
$s.Dispose(); Write-Output "OK"
"""
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True, text=True, timeout=120,
    )
    return "OK" in r.stdout and out.exists()


def load_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        rate, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
        raw = w.readframes(n)
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    if rate != 16000:
        idx = np.linspace(0, len(a) - 1, int(len(a) * 16000 / rate))
        a = np.interp(idx, np.arange(len(a)), a).astype(np.float32)
    return a


def main() -> int:
    ok = True

    # 1. Tray icon builds (image render + menu) without starting its loop.
    from windictoo.tray import Tray

    cfg = Config(model="small", compute_type="int8", language="ru", threads=4)
    dictation = Dictation(cfg)
    tray = Tray(dictation, on_show=lambda: None, on_settings=lambda: None, on_quit=lambda: None)
    assert tray.icon is not None
    tray._on_state(State.RECORDING)  # exercises icon re-render + title
    print("[OK] tray icon + menu build, state update works")

    # 1b. GUI builds (main window + settings tabs + overlay) without mainloop.
    import tkinter as tk

    from windictoo.gui import WinDictooGUI

    gui = WinDictooGUI(cfg, dictation, apply_hotkey=lambda spec: None, on_quit=lambda: None)
    gui.open_settings()
    gui.root.update()  # force widget realization
    assert gui.settings_win is not None and gui.settings_win.winfo_exists()
    print("[OK] GUI main window, settings tabs and overlay build")

    # 1b''. The status pill is no use behind the window being dictated into,
    # which is where it was in 1.10.0. Asked of Windows itself: the style only
    # reads "topmost" once the window really is among those kept in front.
    import ctypes

    user32 = ctypes.windll.user32
    for state in (State.RECORDING, State.TRANSCRIBING, State.DONE):
        gui._render_overlay(state)
        gui.root.lift()
        gui.root.update()
        assert user32.IsWindowVisible(gui.overlay._hwnd), f"no pill while {state}"
        assert user32.GetWindowLongW(gui.overlay._hwnd, -20) & 0x8, f"pill not in front while {state}"
    gui._render_overlay(State.IDLE)
    assert not user32.IsWindowVisible(gui.overlay._hwnd)
    print("[OK] the status pill is in front of all windows")

    # 1b'. On a small laptop the settings are taller than the screen: the
    # window has to stay on it and every tab has to scroll to its last card.
    from ctypes import wintypes

    from windictoo import gui as gui_module

    real_area = gui_module._work_area
    gui_module._work_area = lambda win: wintypes.RECT(0, 0, 1366, 728)
    gui.settings_win.destroy()
    gui.open_settings()
    gui_module._work_area = real_area
    gui.root.update()
    win = gui.settings_win
    assert win.winfo_rooty() + win.winfo_height() <= 728, "settings must not leave the screen"

    def scroll_tabs(widget):
        for child in widget.winfo_children():
            if isinstance(child, gui_module._ScrollTab):
                yield child
            yield from scroll_tabs(child)

    tabs = next(w for w in win.winfo_children() if hasattr(w, "_name_list"))
    areas = list(scroll_tabs(win))
    assert len(areas) == len(tabs._name_list)
    for name, area in zip(tabs._name_list, areas):
        tabs.set(name)
        # CTkTabview.set() hides the other tabs 100 ms later; switching on
        # before that would hide the next one instead.
        until = time.monotonic() + 0.2
        while time.monotonic() < until:
            gui.root.update()
        canvas = area._parent_canvas
        for _ in range(40):
            area.winfo_children()[0].event_generate("<MouseWheel>", delta=-120, x=2, y=2)
            gui.root.update()
        last = area.winfo_children()[-1]
        assert (last.winfo_rooty() + last.winfo_height()
                <= canvas.winfo_rooty() + canvas.winfo_height()), f"{name}: the end is out of reach"
    print("[OK] settings scroll to the end on a 768-pixel screen")

    # 1c. The result box's placeholder must never leak into real content.
    # It shares one editable widget with the transcript, so the risk is that
    # the hint gets copied, kept when the user starts typing, or spliced
    # back in by Ctrl+Z (the box has undo=True) after a dictation.
    from windictoo import i18n

    hint = i18n.t("main.result_placeholder")
    box = lambda: gui.result_box.get("1.0", "end").strip()  # noqa: E731

    assert box() == hint and gui._result_is_placeholder, "hint should show on a fresh window"

    gui.root.clipboard_clear()
    gui.root.clipboard_append("SENTINEL")
    gui._copy_result()
    gui.root.update()
    assert gui.root.clipboard_get() == "SENTINEL", "Copy must ignore the placeholder"

    gui._result_focus_in()
    assert box() == "" and not gui._result_is_placeholder, "focus should clear the hint"
    gui._result_focus_out()
    assert box() == hint, "leaving an untouched box should restore the hint"

    gui._result_focus_in()
    gui.result_box.insert("1.0", "мой текст")
    gui._result_focus_out()
    assert box() == "мой текст", "the hint must never overwrite what the user typed"

    gui._show_result("распознанный текст")
    for _ in range(5):
        try:
            gui.result_box.edit_undo()
        except tk.TclError:
            break  # empty undo stack is exactly what we want
    gui.root.update()
    assert hint not in box(), "Ctrl+Z must not splice the hint into a transcript"

    gui.root.destroy()
    print("[OK] result placeholder never leaks into transcript/clipboard/undo")

    # Fresh dictation for the session test (previous root was destroyed).
    dictation = Dictation(cfg)

    # 2. Hotkey listener starts and stops (registers the OS-level hook).
    fired = {"down": 0, "up": 0}
    hl = HotkeyListener(
        cfg.hotkey,
        on_press=lambda: fired.__setitem__("down", fired["down"] + 1),
        on_release=lambda: fired.__setitem__("up", fired["up"] + 1),
        on_cancel=lambda: None,
    )
    hl.start()
    time.sleep(0.3)
    hl.stop()
    print("[OK] hotkey listener start/stop (registered global hook)")

    # 3. Full session through Dictation via sink, with real transcription.
    wav = Path(__file__).with_name("_smoke.wav")
    if not synth(PHRASE, wav):
        print("[SKIP] no Russian SAPI voice; session test skipped")
        return 0 if ok else 1

    # Pre-load the model so the session isn't waiting on a download.
    Transcriber(cfg).load()  # warms HF cache path
    dictation.transcriber.load()

    result: dict[str, str] = {}
    done = threading.Event()

    def sink(text: str) -> None:
        result["text"] = text
        done.set()

    # Simulate: start recording, feed synthesized audio, process.
    audio = load_wav(wav)
    dictation.start(sink=sink)
    assert dictation.state is State.RECORDING
    # Replace the live mic buffer with our synthesized speech. The recorder
    # decides "too short" from how long the key was held, not from the buffer
    # (the pre-roll window makes every buffer look long enough), so backdate
    # the hold as well or stop() rejects this as a mis-tap.
    dictation.recorder._chunks = [audio]
    dictation.recorder._preroll_samples = 0
    dictation.recorder._hold_started = time.monotonic() - 2.0
    # load_wav() already gives 16 kHz; if the device happened to open at its
    # own native rate, the teardown would "resample" our audio from that rate
    # and mangle it.
    dictation.recorder._stream_rate = 16000
    dictation.stop_and_process()

    if not done.wait(timeout=120):
        print("[FAIL] session did not complete within 120s")
        return 1

    text = result.get("text", "")
    lowered = text.lower()
    hits = [w for w in ("проверка", "запуска", "приложения") if w in lowered]
    if len(hits) >= 2:
        print(f"[OK] full session via Dictation: {text!r}")
    else:
        print(f"[FAIL] unexpected transcript: {text!r}")
        ok = False

    wav.unlink(missing_ok=True)
    print("=== SMOKE PASSED ===" if ok else "=== SMOKE FAILED ===")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
