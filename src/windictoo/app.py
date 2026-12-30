"""Dictation session orchestration."""

from __future__ import annotations

import enum
import logging
import queue
import threading
from collections.abc import Callable

import numpy as np

from . import i18n, insert, refine
from .audio import EmptyRecording, NoInputDevice, Recorder
from .config import Config
from .live import LiveRecognition
from .transcribe import Transcriber

log = logging.getLogger(__name__)


# The microphone is normally open within 0.1 to 0.4 s of the key going down.
MIC_LATE_SEC = 0.7


class State(enum.StrEnum):
    IDLE = "idle"
    RECORDING = "recording"
    TRANSCRIBING = "transcribing"
    REFINING = "refining"
    INSERTING = "inserting"
    DONE = "done"
    CANCELLED = "cancelled"
    ERROR = "error"


class _Session:
    """One dictation, from the key going down to its text being inserted."""

    def __init__(self, sink: Callable[[str], None] | None, target_hwnd: int) -> None:
        # When set, the result goes here instead of into the focused app.
        self.sink = sink
        self.target_hwnd = target_hwnd
        self.cancelled = threading.Event()
        # The microphone work of one dictation and of the next must not mix:
        # it is started only after the previous one was `captured`, and stopped
        # only after it was `opened`. Each step may take a while (a device
        # needs up to 0.4 s to open, a release records on for tail_ms) and
        # they run on threads of their own.
        self.opened = threading.Event()
        self.captured = threading.Event()
        self.started = False  # False after `opened`: nothing is being recorded
        self.late = False  # the user has been told that it takes unusually long
        self.live: LiveRecognition | None = None
        self.audio: np.ndarray | None = None


class Dictation:
    """Records one dictation at a time and works the finished ones off in
    order, so the next can be spoken while the last is still being recognised.

    Until 1.9.0 one dictation had to be recognised, typed and shown as "done"
    for 1.5 s before the key worked again; a press in between was lost without
    a word, and so was everything said into it. Andrey, 27.12.2026: «На нашей
    нужно всегда подождать, потому что можно надиктовать, а она ещё не
    сработала».
    """

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.recorder = Recorder(cfg)
        self.recorder.on_device_retired = self._forget_pinned_device
        self.transcriber = Transcriber(cfg)
        # What the user sees: the recording if there is one, otherwise the
        # dictation being worked on.
        self.state = State.IDLE
        self.message = ""
        self.on_state_change: Callable[[State], None] | None = None
        # Returns True if the given HWND belongs to WinDictoo itself, so we never
        # capture our own window as the insertion target.
        self.is_own_window: Callable[[int], bool] | None = None
        # Guards everything below, and the state above.
        self._lock = threading.RLock()
        self._recording: _Session | None = None
        self._previous: _Session | None = None
        self._pending: list[_Session] = []  # released, text not inserted yet
        self._queue: queue.SimpleQueue[_Session] = queue.SimpleQueue()
        self._worker: threading.Thread | None = None
        # Something the user should read about an earlier dictation, held back
        # while a newer one is being recorded.
        self._notice = ""
        self._shown = 0  # counts state changes, see _reset_later
        # Told from a thread of its own, in order. The window's handler waits
        # for the window's thread, which may itself be waiting in here for the
        # lock or the microphone.
        self._changes: queue.SimpleQueue[State] = queue.SimpleQueue()
        threading.Thread(target=self._announce, name="state-changes", daemon=True).start()

    @property
    def busy(self) -> bool:
        """True while a released dictation still waits for its text."""
        return any(not s.cancelled.is_set() for s in list(self._pending))

    def _forget_pinned_device(self, device: object) -> None:
        """Stop pinning a microphone just caught delivering nothing usable.

        The recorder skips it for the rest of the session, but the choice in
        the settings outlives the session, and every single launch would spend
        two holds rediscovering that it is dead.
        Falling back to the system default costs nothing if the device comes
        back — Windows hands it over again — and saves those two holds.
        """
        # Only a retirement of the chosen microphone itself: pinned_index is
        # None when nothing is chosen or it was not connected, and then the
        # retired device is a fallback that the settings never named.
        pinned = self.recorder.pinned_index
        if not self.cfg.input_device_name or pinned is None or device != pinned:
            return
        log.warning("input device %s dropped from the settings; following the "
                    "system default from now on", device)
        self.cfg.input_device_name = None
        self.cfg.save()

    def warm_up(self) -> None:
        """Open the microphone ahead of the first hotkey, if the user asked
        for that (Config.mic_mode "always"). Failure is not fatal — the next
        start() retries and reports properly — so this only logs."""
        if self.cfg.mic_mode != "always":
            return
        try:
            self.recorder.ensure_stream()
        except Exception as exc:  # noqa: BLE001
            log.info("could not pre-open the microphone: %s", exc)

    def shutdown(self) -> None:
        """Release the microphone on the way out, so the in-use indicator
        clears even when the stream was being held open."""
        self.recorder.release()

    def _set_state(self, state: State, message: str = "") -> None:
        with self._lock:
            self.state = state
            self.message = message
            self._shown += 1
            self._changes.put(state)
        log.debug("state -> %s %s", state, message)

    def _announce(self) -> None:
        while True:
            state = self._changes.get()
            if self.on_state_change:
                try:
                    self.on_state_change(state)
                except Exception:  # noqa: BLE001
                    log.exception("state change handler failed")

    def _report(self, state: State, message: str = "") -> None:
        """Show how a released dictation is getting on - unless a newer one is
        being recorded, which is then what the user needs to see."""
        with self._lock:
            if self._recording is not None:
                self._notice = message or self._notice
                return
            if state in (State.DONE, State.ERROR):
                message, self._notice = message or self._notice, ""
            self._set_state(state, message)

    def start(self, sink: Callable[[str], None] | None = None) -> None:
        """Begin recording. `sink` receives the text instead of the app the
        user is in."""
        with self._lock:
            if self._recording is not None:
                return
            # Remember the field the user is in *now*, before anything can
            # steal focus, so the text lands there after transcription.
            hwnd = insert.foreground_window()
            if self.is_own_window is not None and self.is_own_window(hwnd):
                hwnd = 0  # don't target our own window
            session = _Session(sink, hwnd)
            previous, self._previous = self._previous, session
            self._recording = session
            self._set_state(State.RECORDING)
        late = threading.Timer(MIC_LATE_SEC, self._tell_microphone_is_late, (session,))
        late.daemon = True
        late.start()
        if previous is not None:
            previous.captured.wait()
        problem = None
        try:
            if not session.cancelled.is_set():
                self.recorder.start()
                session.started = True
                session.live = self._recognise_live()
        except NoInputDevice:
            log.warning("no microphone is connected")
            problem = i18n.t("app.no_microphone")
        except Exception as exc:  # noqa: BLE001
            log.exception("could not start recording")
            problem = i18n.t("app.mic_unavailable", error=exc)
        finally:
            late.cancel()
            if not session.started:
                session.captured.set()
            with self._lock:
                session.opened.set()
                if self._recording is session and self.message:
                    self._set_state(State.RECORDING)  # now it is listening
        if problem is not None:
            with self._lock:
                if self._recording is session:
                    self._recording = None
            self._report(State.ERROR, problem)
            self._reset_later()

    def _tell_microphone_is_late(self, session: _Session) -> None:
        """Windows' audio can stand still for many seconds (see
        Recorder._close_stream); "listening" would be a lie until it is back,
        and everything said meanwhile is lost."""
        with self._lock:
            if self._recording is session and not session.opened.is_set():
                session.late = True
                self._set_state(State.RECORDING, i18n.t("app.mic_opening"))

    def _recognise_live(self) -> LiveRecognition | None:
        try:
            return LiveRecognition(self.transcriber, *self.recorder.live_blocks())
        except Exception:  # noqa: BLE001 - the recording itself is running
            log.exception("could not recognise while recording")
            return None

    def stop_and_process(self) -> None:
        with self._lock:
            session = self._recording
            if session is None:
                return
            self._recording = None
            self._pending.append(session)
            self._set_state(State.TRANSCRIBING)
        session.opened.wait()
        if not session.started:  # already reported, or cancelled
            self._drop(session)
            return
        problem = None
        try:
            problem = self._capture(session)
            if problem is None:
                self._hand_over(session)
        finally:
            session.captured.set()
        if problem is not None:
            if session.live is not None:
                session.live.cancel()
            self._drop(session)
            if not session.cancelled.is_set():
                self._report(State.ERROR, problem)
                self._reset_later()

    def _drop(self, session: _Session) -> None:
        with self._lock:
            self._pending.remove(session)

    def _capture(self, session: _Session) -> str | None:
        """End the recording; returns what to tell the user if it is no use."""
        chosen_before = self.cfg.input_device_name
        try:
            session.audio = self.recorder.stop()
        except EmptyRecording as exc:
            if exc.reason != "silent":
                # Not "too short" to somebody who held the key for seconds.
                return i18n.t("app.mic_was_late" if session.late else "app.too_short")
            # Name the microphone: "the microphone hears nothing" left the
            # user guessing which one, twice (19.09 and 05.10.2026), and the
            # answer was only in the log. If this very hold made the recorder
            # give up on the chosen one, say where it is going instead.
            device = self.recorder.active_device_name
            if chosen_before and not self.cfg.input_device_name:
                return i18n.t("app.mic_switched_to_default", device=chosen_before)
            if device:
                return i18n.t("app.mic_silent_named", device=device)
            return i18n.t("app.mic_silent")
        except Exception as exc:  # noqa: BLE001
            log.exception("could not stop recording")
            return str(exc)
        return None

    def _hand_over(self, session: _Session) -> None:
        with self._lock:
            self._queue.put(session)
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="dictations", daemon=True)
                self._worker.start()

    def _work(self) -> None:
        while True:
            self._pipeline(self._queue.get())

    def _pipeline(self, session: _Session) -> None:
        try:
            self._deliver(session)
        except Exception as exc:  # noqa: BLE001
            log.exception("pipeline failed")
            self._report(State.ERROR, str(exc))
        finally:
            session.audio = None
            self._drop(session)
        self._reset_later()

    def _deliver(self, session: _Session) -> None:
        """Recognise one recording and put its text where it belongs."""
        # A cancelled session must produce no side effects at all.
        if session.cancelled.is_set():
            return
        self._report(State.TRANSCRIBING)
        transcriber, live = self.transcriber, session.live
        if live is not None and live.transcriber is transcriber:
            text, _ = live.finish(session.audio)
        else:  # nothing recognised on the way, or by a model no longer in use
            text, _ = transcriber.transcribe(session.audio)
        if session.cancelled.is_set():
            return
        if not text:
            self._report(State.ERROR, i18n.t("app.no_speech"))
            return

        if self.cfg.refine_enabled and self.cfg.ollama_model:
            self._report(State.REFINING)
            text, fell_back = refine.refine(
                text,
                self.cfg.ollama_endpoint,
                self.cfg.ollama_model,
                self.cfg.refine_timeout,
            )
            if session.cancelled.is_set():
                return
            if fell_back:
                self._notice = i18n.t("app.refine_fallback")

        if session.sink is not None:
            session.sink(text)
            self._report(State.DONE)
            return

        self._report(State.INSERTING)
        status = insert.insert(
            text,
            self.cfg.restore_clipboard,
            session.target_hwnd,
            self.cfg.insertion_method,
            dictating=lambda: self._recording is not None,
        )
        # "typed" is the default path (SendInput straight into the field)
        # and used to fall into the else below, so every successful
        # dictation ended with "the text is in the clipboard, paste it
        # with Ctrl+V" — advice that was both wrong and impossible to
        # follow, since that path never touches the clipboard.
        if status in ("typed", "pasted"):
            self._report(State.DONE)
        elif status == "clipboard_only":
            self._report(State.DONE, i18n.t("app.clipboard_paste_hint"))
        else:
            self._report(State.ERROR, i18n.t("app.insert_failed"))

    def cancel(self) -> None:
        """Drop the dictation being recorded; with none, those not inserted yet."""
        with self._lock:
            session, self._recording = self._recording, None
            dropped = [session] if session is not None else list(self._pending)
            if not dropped:
                return
            for each in dropped:
                each.cancelled.set()
            message, self._notice = self._notice, ""
            self._set_state(State.CANCELLED, message)
        if session is not None:
            session.opened.wait()
            if session.started:
                self.recorder.cancel()
            if session.live is not None:
                session.live.cancel()
            session.captured.set()
        self._reset_later()
        log.info("cancelled by user")

    def _reset_later(self, delay: float = 1.5) -> None:
        """Let the outcome be read for a moment, then show what comes next.
        Only the display waits for this; the hotkey works all along."""
        shown = self._shown

        def reset() -> None:
            with self._lock:
                if shown == self._shown and self.state in (State.DONE, State.CANCELLED, State.ERROR):
                    self._set_state(State.TRANSCRIBING if self.busy else State.IDLE)

        threading.Timer(delay, reset).start()

    # Hotkey entry points -------------------------------------------------

    def on_hotkey_down(self) -> None:
        if self.cfg.mode == "hold":
            self.start()
        elif self._recording is None:
            self.start()
        else:
            self.stop_and_process()

    def on_hotkey_up(self) -> None:
        if self.cfg.mode == "hold":
            self.stop_and_process()
