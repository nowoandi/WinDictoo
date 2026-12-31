"""End-to-end and unit checks.

The integration test synthesises speech with Windows SAPI and runs it through
the real Whisper model, so the transcription path is exercised for real rather
than mocked. It is skipped (never silently passed) when SAPI has no voice for
the language.
"""

from __future__ import annotations


import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

from windictoo import hotkey, i18n, refine, update
from windictoo.config import Config
from windictoo.transcribe import Transcriber, normalize_whitespace, strip_artifacts


# --- pure logic -------------------------------------------------------------


def test_strip_artifacts_removes_annotations():
    assert strip_artifacts("привет [музыка] мир").strip() == "привет   мир".strip()
    assert "(so to speak)" in strip_artifacts("keep (so to speak) this")
    assert strip_artifacts("hi (applause) there").count("applause") == 0


def test_normalize_whitespace():
    assert normalize_whitespace("  a   b \n\n  c  ") == "a b\nc"


def test_hotkey_parse():
    mods, main = hotkey.parse(["ctrl", "alt", "space"])
    assert mods == ["ctrl", "alt"]
    assert hotkey.describe(["ctrl", "alt", "space"]) == "Ctrl + Alt + Space"


def test_hotkey_rejects_modifier_only():
    with pytest.raises(ValueError):
        hotkey.parse(["ctrl", "alt"])


def test_token_to_vk():
    assert hotkey.token_to_vk("space") == 0x20
    assert hotkey.token_to_vk("a") == 0x41
    assert hotkey.token_to_vk("1") == 0x31
    assert hotkey.token_to_vk("weird") is None
    assert hotkey.token_to_vk("f1") == 0x70
    assert hotkey.token_to_vk("f9") == 0x78
    assert hotkey.token_to_vk("f12") == 0x7B
    assert hotkey.token_to_vk("f13") == 0x7C
    assert hotkey.token_to_vk("f24") == 0x87
    assert hotkey.token_to_vk("f25") is None


def _feed_hotkey(hk, events_msg_vk):
    """Drive the win32 filter with synthetic (msg, vk) events; return which
    events were suppressed."""
    suppressed = []

    class _FakeListener:
        def suppress_event(self):
            suppressed.append(True)
            raise RuntimeError("SUPPRESS")  # mirrors pynput raising to signal

    hk._listener = _FakeListener()
    hk._fire = lambda fn: fn()  # run callbacks synchronously for the test

    class _Data:
        def __init__(self, vk):
            self.vkCode = vk

    for msg, vk in events_msg_vk:
        try:
            hk._win32_filter(msg, _Data(vk))
        except RuntimeError:
            pass
    return suppressed


def test_hotkey_suppresses_main_key_and_fires_once():
    """Ctrl+Alt+Space: Space is swallowed (incl. auto-repeat); press/release
    fire exactly once."""
    fired = []
    hk = hotkey.HotkeyListener(
        ["ctrl", "alt", "space"],
        on_press=lambda: fired.append("down"),
        on_release=lambda: fired.append("up"),
        on_cancel=lambda: fired.append("cancel"),
        suppress=True,
    )
    kd, ku = 0x0100, 0x0101
    suppressed = _feed_hotkey(hk, [
        (kd, 0x11),  # Ctrl down
        (kd, 0x12),  # Alt down
        (kd, 0x20),  # Space down -> fire "down", suppress
        (kd, 0x20),  # Space auto-repeat -> suppress, no fire
        (kd, 0x20),  # Space auto-repeat -> suppress, no fire
        (ku, 0x20),  # Space up -> fire "up", suppress
        (ku, 0x12),  # Alt up
        (ku, 0x11),  # Ctrl up
    ])
    assert fired == ["down", "up"]
    assert len(suppressed) == 4  # 3 downs + 1 up


@pytest.mark.parametrize("events", [
    "ctrl+ space+ space+ ctrl- space+ space+ space-",  # Ctrl let go a moment before Space
    "ctrl+ space+ ctrl- space+ ctrl+ space+ space- ctrl-",  # Ctrl slips in the middle
    "ctrl+ space+ space- ctrl-",
])
def test_one_hold_is_one_dictation_whatever_ctrl_does(events):
    """The hold ended with whichever key came up first, and the auto-repeat of
    a Space still down began another dictation at once. Before 1.10.0 nobody
    saw that, a dictation had to be finished before the next could start; after
    it, 28 of 420 recordings (28.-31.12.2026) were such second halves."""
    fired = []
    hk = hotkey.HotkeyListener(["ctrl", "space"], on_press=lambda: fired.append("down"),
                               on_release=lambda: fired.append("up"),
                               on_cancel=lambda: fired.append("cancel"))
    vks = {"ctrl": 0xA2, "space": 0x20}
    suppressed = _feed_hotkey(hk, [(0x0100 if e[-1] == "+" else 0x0101, vks[e[:-1]])
                                   for e in events.split()])
    assert fired == ["down", "up"]
    assert len(suppressed) == events.count("space"), "no Space may reach the application"
    # And the next press works as the first one did.
    _feed_hotkey(hk, [(0x0100, 0xA2), (0x0100, 0x20), (0x0101, 0x20), (0x0101, 0xA2)])
    assert fired == ["down", "up"] * 2


def test_hotkey_does_not_suppress_plain_space():
    """Without the modifiers, Space is a normal key: never suppressed/fired."""
    fired = []
    hk = hotkey.HotkeyListener(
        ["ctrl", "alt", "space"],
        on_press=lambda: fired.append("down"),
        on_release=lambda: fired.append("up"),
        on_cancel=lambda: fired.append("cancel"),
        suppress=True,
    )
    kd, ku = 0x0100, 0x0101
    suppressed = _feed_hotkey(hk, [(kd, 0x20), (ku, 0x20)])  # bare Space
    assert fired == []
    assert suppressed == []


def test_refine_rejects_non_loopback():
    with pytest.raises(refine.NonLocalEndpoint):
        refine.check_loopback("http://evil.example.com:11434")
    refine.check_loopback("http://127.0.0.1:11434")
    refine.check_loopback("http://localhost:11434")


def test_refine_falls_back_when_server_absent():
    # Nothing is listening on this port; must return the raw text, not raise.
    text, fell_back = refine.refine("привет мир", "http://127.0.0.1:59999", "x", 1.0)
    assert text == "привет мир"
    assert fell_back is True


def test_refine_validate_rejects_meta_response():
    ok, _ = refine.validate("привет мир", "Вот исправленный текст: Привет, мир!")
    assert ok is False
    ok, _ = refine.validate("привет мир", "Привет, мир!")
    assert ok is True


def test_refine_validate_rejects_bloat():
    ok, reason = refine.validate("да", "да " + "и ещё много выдуманного текста " * 20)
    assert ok is False
    assert "longer" in reason


def test_audio_resample_preserves_duration_and_signal():
    from windictoo import audio

    # A 1-second 440 Hz tone captured at 48 kHz (WASAPI's typical native
    # rate on this machine) must resample to ~16000 samples at 16 kHz
    # without collapsing to silence.
    t = np.linspace(0, 1.0, 48000, endpoint=False)
    tone = np.sin(2 * np.pi * 440 * t).astype(np.float32)
    resampled = audio._resample(tone, 48000, 16000)
    assert abs(len(resampled) - 16000) <= 1
    assert np.abs(resampled).max() > 0.5  # signal survived, not silence

    # No-op when rates already match, and empty input never raises.
    assert audio._resample(tone, 16000, 16000) is tone
    assert audio._resample(np.zeros(0, dtype=np.float32), 48000, 16000).size == 0


def test_quick_tap_never_strands_an_open_stream():
    """Reproduces the 0xc0000005 crash: stop() arriving while start() is still
    opening its (slow) stream.

    The old code set is_recording before opening, so stop() saw _stream is
    None, closed nothing, and start() then assigned a live stream nobody would
    ever close. Python collected that orphan while PortAudio still held its
    callback pointer — the next audio block jumped into freed memory.

    Here the open is deliberately slowed and stop() is fired in the middle.
    Every stream that gets opened must also get closed.

    Pinned to mic_mode="on_demand" so "closed" means "closed by the time stop()
    returns". The other modes keep the stream deliberately — that is what
    test_lazy_mode_keeps_the_stream_but_still_releases_it covers.
    """
    import threading
    import time

    from windictoo import audio

    opened, closed = [], []

    class FakeStream:
        def __init__(self, rate):
            self.rate = rate
            opened.append(self)

        def start(self):
            time.sleep(0.25)  # a real slow open (probe + retry)

        def stop(self):
            pass

        def close(self):
            closed.append(self)

    rec = audio.Recorder(Config(mic_mode="on_demand"))
    rec._make_stream = lambda device, rate: (lambda s: (s.start(), s)[1])(FakeStream(rate))

    threading.Thread(target=lambda: rec.start(device=None), daemon=True).start()
    time.sleep(0.05)  # land squarely inside the open
    with pytest.raises(audio.EmptyRecording):
        rec.stop()
    assert rec._wait_closed(2.0)

    assert opened, "the test must actually open a stream to be meaningful"
    assert len(closed) == len(opened), (
        f"stranded stream: opened {len(opened)}, closed {len(closed)}"
    )
    assert rec._stream is None
    assert rec.is_recording is False


def test_failed_open_does_not_wedge_the_recorder():
    """A device that fails to open must leave is_recording False. It used to
    stay True, so every later start() returned at the guard and dictation was
    dead until the app restarted."""
    from windictoo import audio

    rec = audio.Recorder()

    def always_fails(device, rate):
        raise RuntimeError("no such device")

    rec._make_stream = always_fails
    with pytest.raises(Exception):
        rec.start(device=None)
    assert rec.is_recording is False, "a failed open must not wedge the recorder"
    assert rec._stream is None


def test_sample_rate_is_cached_per_device():
    """A device that rejects 16 kHz must be probed once, not on every
    recording — that probe cost hundreds of ms and widened the race window."""
    from windictoo import audio

    rec = audio.Recorder()
    attempts = []

    class FakeStream:
        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    def picky(device, rate):
        attempts.append(rate)
        if rate == audio.SAMPLE_RATE:
            raise RuntimeError("Invalid sample rate")
        return FakeStream()

    rec._make_stream = picky
    rec._rate_cache[7] = 48000  # already learned
    stream, rate = rec._open_stream(7)
    assert rate == 48000
    assert attempts == [48000], f"cached rate should be used directly, got {attempts}"


def test_silent_device_is_dropped_from_the_fallback_chain(monkeypatch):
    """An input that opens cleanly and then hands over nothing but zeros — a line
    input with an empty socket being the usual culprit — used to be chosen again
    on every hold, so dictation stayed dead for a whole session while the log
    filled up with "rejected as silent". The existing fallback cannot catch it,
    because the open succeeds; after SILENT_STRIKES such holds the device has to
    be skipped and the next candidate opened instead. One silent hold must not be
    enough, since a hardware mute switch reads exactly the same. Both microphone
    modes are checked: "on_demand" closes the stream earlier inside stop(), which
    is easy to break by gating the decision on a still-open stream.
    """
    import time

    from windictoo import audio

    class FakeStream:
        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(audio, "_reread_devices", lambda: None)
    monkeypatch.setattr(audio, "input_devices", lambda: [(27, "Line in (Realtek)")])

    def check(mode):
        rec = audio.Recorder(
            Config(input_device_name="Line in (Realtek)", mic_mode=mode,
                   preroll_ms=0, tail_ms=0)
        )
        opened: list[int | None] = []

        def fake_make(device, rate):
            opened.append(device)
            return FakeStream()

        rec._make_stream = fake_make

        def silent_hold():
            rec.ensure_stream()
            # Stand in for the PortAudio callback handing over a silent block.
            with rec._lock:
                rec.is_recording = True
                rec._chunks = [np.zeros(audio.SAMPLE_RATE, dtype=np.float32)]
            rec._hold_started = time.monotonic() - 1.0
            with pytest.raises(audio.EmptyRecording):
                rec.stop()

        silent_hold()
        assert 27 not in rec._silent_devices, (
            f"[{mode}] one silent hold must not condemn a device"
        )
        silent_hold()
        assert 27 in rec._silent_devices, (
            f"[{mode}] an input silent {audio.SILENT_STRIKES} holds running must be dropped"
        )

        rec.ensure_stream()
        assert opened[-1] != 27, (
            f"[{mode}] should have moved off the silent input, opened {opened}"
        )

    check("lazy")
    check("on_demand")


def test_is_on_disk_rejects_a_metadata_only_cache(tmp_path, monkeypatch):
    """A download that crashed leaves "refs" and "trees" behind and no snapshot.
    The model folder then exists, so the model read as installed everywhere —
    and picking it failed with whatever broke deepest inside the loader instead
    of with "it is not downloaded". Parakeet sat in exactly this state while
    looking present, which is what this check exists to catch.
    """
    import os

    from windictoo import engine

    model = engine.spec("gigaam-v3-ru")
    root = tmp_path / "onnx"
    monkeypatch.setattr(engine, "ONNX_MODELS_DIR", root)
    directory = root / ("models--" + model.hf_repo.replace("/", "--"))
    sha = "322c3b29492673eb7d0b434bfa9dfb8653e34d02"

    assert engine.is_on_disk(model) is False, "nothing on disk at all"

    # Metadata only: exactly the state a crashed download leaves.
    (directory / "refs").mkdir(parents=True)
    (directory / "refs" / "main").write_text(sha, encoding="utf-8")
    (directory / "trees").mkdir()
    (directory / "trees" / f"{sha}.json").write_text("{}", encoding="utf-8")
    assert engine.is_on_disk(model) is False, "refs+trees is not a model"
    assert engine.bytes_on_disk(model) > 0, (
        "the stub does occupy bytes - which is why size alone cannot decide"
    )

    # A snapshot holding only the small files is still a partial download.
    snapshot = directory / "snapshots" / sha
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    (snapshot / "v3_e2e_rnnt_vocab.txt").write_text("a" * 13354, encoding="utf-8")
    assert engine.is_on_disk(model) is False, "config and vocabulary are not weights"

    # Now the weights. Sparse, so the test does not write 150 MB.
    weights = snapshot / "v3_e2e_rnnt_encoder.int8.onnx"
    weights.write_bytes(b"")
    os.truncate(weights, 150 * 1024 * 1024)
    assert engine.is_on_disk(model) is True, "weights present, model is usable"


def test_missing_model_is_reported_as_missing_not_as_a_loader_crash(monkeypatch):
    """The backends report a model absent from the cache as whatever failed
    deepest inside huggingface_hub — an AttributeError from a progress bar, in
    the case that prompted this — and the interface showed that verbatim. A
    model that *is* on disk must still surface its original error, because then
    the fault is real and hiding it would be worse.
    """
    from windictoo import engine, transcribe

    class Boom:
        def load(self):
            raise AttributeError("'NoneType' object has no attribute 'write'")

    monkeypatch.setattr(engine, "make", lambda cfg, spec: Boom())

    monkeypatch.setattr(engine, "is_on_disk", lambda spec: False)
    with pytest.raises(transcribe.ModelNotDownloaded) as caught:
        transcribe.Transcriber(Config(model="gigaam-v3-ru")).load()
    assert caught.value.spec.id == "gigaam-v3-ru"
    assert "GigaAM" in str(caught.value)

    monkeypatch.setattr(engine, "is_on_disk", lambda spec: True)
    with pytest.raises(AttributeError):
        transcribe.Transcriber(Config(model="gigaam-v3-ru")).load()


def test_retiring_a_silent_device_notifies_its_owner(monkeypatch):
    """The recorder must announce a retirement, not just act on it: the skip
    list lives for one session only."""
    import time

    from windictoo import audio

    class FakeStream:
        def start(self): pass
        def stop(self): pass
        def close(self): pass

    monkeypatch.setattr(audio, "_reread_devices", lambda: None)
    monkeypatch.setattr(audio, "input_devices", lambda: [(27, "Line in (Realtek)")])
    rec = audio.Recorder(
        Config(input_device_name="Line in (Realtek)", mic_mode="on_demand",
               preroll_ms=0, tail_ms=0)
    )
    rec._make_stream = lambda device, rate: FakeStream()
    retired = []
    rec.on_device_retired = retired.append

    for _ in range(audio.SILENT_STRIKES):
        rec.ensure_stream()
        with rec._lock:
            rec.is_recording = True
            rec._chunks = [np.zeros(audio.SAMPLE_RATE, dtype=np.float32)]
        rec._hold_started = time.monotonic() - 1.0
        with pytest.raises(audio.EmptyRecording):
            rec.stop()

    assert retired == [27], f"expected one retirement of device 27, got {retired}"


def test_a_silent_device_stops_being_pinned_in_the_settings(monkeypatch):
    """The skip list dies with the session but the chosen microphone does not,
    so a dead choice would make every launch spend two holds rediscovering that
    it is dead. Retiring the chosen microphone must clear the choice, leaving
    the app on the system default — which costs nothing if the device returns.
    """
    from windictoo import app, engine
    from windictoo import config as config_mod

    monkeypatch.setattr(engine, "make", lambda cfg, spec: object())
    saved = []
    monkeypatch.setattr(config_mod.Config, "save",
                        lambda self: saved.append(self.input_device_name))

    cfg = Config(input_device_name="Headset")
    dictation = app.Dictation(cfg)
    assert dictation.recorder.on_device_retired is not None, (
        "the recorder has to be wired to whoever owns the settings"
    )
    dictation.recorder._pinned_index = 21  # what "Headset" resolved to on open

    dictation.recorder.on_device_retired(15)
    assert cfg.input_device_name == "Headset" and saved == [], (
        "another input going silent must not touch the choice"
    )

    dictation.recorder.on_device_retired(21)
    assert cfg.input_device_name is None
    assert saved == [None], "the change has to survive the restart"


def test_a_fallback_retiring_leaves_an_unconnected_choice_alone(monkeypatch):
    """When the chosen microphone is not connected, the recorder falls back to
    the default, and pinned_index is None. A retirement of that fallback says
    nothing about the chosen microphone and must not clear it."""
    from windictoo import app, engine
    from windictoo import config as config_mod

    monkeypatch.setattr(engine, "make", lambda cfg, spec: object())
    monkeypatch.setattr(config_mod.Config, "save", lambda self: None)
    cfg = Config(input_device_name="Headset")
    dictation = app.Dictation(cfg)
    dictation.recorder._pinned_index = None
    dictation.recorder.on_device_retired(None)
    assert cfg.input_device_name == "Headset"


def test_the_chosen_microphone_is_found_by_name_after_renumbering(monkeypatch):
    """29.09.2026: the settings held index 23, which by then meant a Realtek
    speaker output - it opened without error and never delivered a sample,
    while the headset sat at 18. A name survives renumbering; an index doesn't.
    """
    from windictoo import audio

    class FakeStream:
        def start(self): pass
        def stop(self): pass
        def close(self): pass

    opened = []

    def make(device, rate):
        opened.append(device)
        return FakeStream()

    listing = [[(18, "Kopfhörer (PLT V5200 Series)"), (23, "PC-Lautsprecher")]]
    monkeypatch.setattr(audio, "_reread_devices", lambda: None)
    monkeypatch.setattr(audio, "_preferred_input_device", lambda: None)
    monkeypatch.setattr(audio, "input_devices", lambda: listing[0])

    rec = audio.Recorder(Config(input_device_name="Kopfhörer (PLT V5200 Series)",
                                mic_mode="on_demand"))
    rec._make_stream = make
    rec.ensure_stream()
    assert opened[-1] == 18 and rec.pinned_index == 18
    rec._close_stream()

    listing[0] = [(5, "PC-Lautsprecher"), (9, "Kopfhörer (PLT V5200 Series)")]
    rec.ensure_stream()
    assert opened[-1] == 9, f"should have followed the name to 9, opened {opened}"
    rec._close_stream()

    listing[0] = [(5, "PC-Lautsprecher")]  # headset switched off
    rec.ensure_stream()
    assert opened[-1] is None, "an absent choice falls back to the default"
    assert rec.pinned_index is None


def test_a_legacy_device_number_is_dropped_when_the_config_loads(tmp_path, monkeypatch):
    """A number saved by an older build cannot be trusted to mean the same
    microphone any more; guessing a name from it could pin the wrong one."""
    import json

    from windictoo import config as config_mod

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"input_device_index": 23, "mic_mode": "lazy"}),
                    encoding="utf-8")
    monkeypatch.setattr(config_mod, "CONFIG_PATH", path)
    cfg = config_mod.Config.load()
    assert cfg.input_device_index is None and cfg.input_device_name is None
    assert cfg.mic_mode == "lazy", "the rest of the file still loads"


def test_a_device_that_delivers_no_samples_at_all_is_retired(monkeypatch):
    """29.09.2026: the device opened, and not one sample ever arrived - "captured
    no audio at all" on every hold. The 1.8.5 rule counted only exact zeros, so
    this dead input was never retired and stayed chosen indefinitely."""
    import time

    from windictoo import audio

    class FakeStream:
        def start(self): pass
        def stop(self): pass
        def close(self): pass

    monkeypatch.setattr(audio, "_reread_devices", lambda: None)
    monkeypatch.setattr(audio, "input_devices", lambda: [(23, "PC-Lautsprecher")])
    rec = audio.Recorder(Config(input_device_name="PC-Lautsprecher", mic_mode="lazy",
                                preroll_ms=0, tail_ms=0))
    rec._make_stream = lambda device, rate: FakeStream()
    retired = []
    rec.on_device_retired = retired.append

    for _ in range(audio.SILENT_STRIKES):
        rec.ensure_stream()
        with rec._lock:
            rec.is_recording = True
            rec._chunks = []  # the callback never fired
        rec._hold_started = time.monotonic() - 1.0
        with pytest.raises(audio.EmptyRecording):
            rec.stop()

    assert retired == [23], f"expected device 23 retired, got {retired}"
    assert 23 in rec._silent_devices


def test_a_device_list_frozen_at_startup_is_reread_before_opening(monkeypatch):
    """PortAudio lists devices once, at start-up. WinDictoo autostarts with
    Windows, before the headset is switched on, so on 26.09.2026 the headset did
    not exist for the process and every dictation failed with "Error querying
    device -1" - while Windows' own dictation used the same headset happily.
    Every fresh open has to start from a freshly read device list.
    """
    from windictoo import audio

    class FakeStream:
        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    state = {"fresh": False, "rereads": 0}

    def reread():
        state["fresh"] = True
        state["rereads"] += 1

    def make(device, rate):
        if not state["fresh"]:
            raise RuntimeError("Error querying device -1")
        return FakeStream()

    monkeypatch.setattr(audio, "_reread_devices", reread)
    rec = audio.Recorder(Config(mic_mode="on_demand"))
    rec._make_stream = make

    rec.ensure_stream()

    assert state["rereads"] == 1, "the list is re-read once, before opening"
    assert rec._stream is not None


def test_per_device_state_survives_a_reread_unless_the_list_changed(monkeypatch):
    """A re-read happens before every fresh open, and mic_mode "on_demand"
    reopens for every hold - so clearing per-device state on each re-read would
    stop the silent-device count from ever reaching SILENT_STRIKES. It may only
    go when the list changed, since only then can a number mean another device.
    """
    from windictoo import audio

    monkeypatch.setattr(audio, "_reread_devices", lambda: None)
    rec = audio.Recorder()
    rec._rate_cache[5] = 44100
    rec._silent_devices.add(5)
    rec._silent_runs[5] = 1

    signatures = iter([("same",), ("same",)])
    monkeypatch.setattr(audio, "_device_signature", lambda: next(signatures))
    rec._refresh_device_list()
    assert rec._rate_cache == {5: 44100} and 5 in rec._silent_devices
    assert rec._silent_runs == {5: 1}

    signatures = iter([("before",), ("after",)])
    monkeypatch.setattr(audio, "_device_signature", lambda: next(signatures))
    rec._refresh_device_list()
    assert not rec._rate_cache and not rec._silent_devices and not rec._silent_runs


def test_no_capture_device_at_all_is_reported_by_name(monkeypatch):
    """With nothing connected, the user used to read "Error querying device -1".
    When even a fresh device list holds no input, the failure has to say so."""
    from windictoo import audio

    def make(device, rate):
        raise RuntimeError("Error querying device -1")

    def query_devices(*args, **kwargs):
        # No argument: the whole list, which is empty. With one: a device's
        # details, asked for while probing its native sample rate.
        return [] if not args else {"default_samplerate": 48000}

    monkeypatch.setattr(audio, "_reread_devices", lambda: None)
    monkeypatch.setattr(audio.sd, "query_devices", query_devices)
    rec = audio.Recorder(Config(mic_mode="on_demand"))
    rec._make_stream = make
    with pytest.raises(audio.NoInputDevice):
        rec.ensure_stream()


def test_settings_list_leaves_an_open_stream_alone(monkeypatch):
    """Re-initialising PortAudio closes every stream it has, so the Settings
    window may refresh the list only while the recorder holds none."""
    from windictoo import audio

    calls = []
    monkeypatch.setattr(audio, "_reread_devices", lambda: calls.append(1))
    rec = audio.Recorder()
    rec._stream = object()  # stands in for an open stream
    rec.list_input_devices()
    assert calls == [], "an open stream must not be torn down by a re-read"
    rec._stream = None
    rec.list_input_devices()
    assert calls == [1]


def test_no_microphone_is_told_to_the_user_in_words(monkeypatch):
    from windictoo import app, audio, engine

    monkeypatch.setattr(engine, "make", lambda cfg, spec: object())
    dictation = app.Dictation(Config())

    def no_device(*args, **kwargs):
        raise audio.NoInputDevice("no capture device is connected")

    dictation.recorder.start = no_device
    monkeypatch.setattr(dictation, "_reset_later", lambda: None)
    dictation.start()

    assert dictation.state is app.State.ERROR
    assert dictation.message == i18n.t("app.no_microphone")
    assert "-1" not in dictation.message


REALTEK = "Headset Microphone (Realtek(R) Audio)"
RODE = "Mikrofon (RODE NT-USB)"


def _two_microphones(monkeypatch, chosen, default=31):
    """A Dictation whose recorder sees the RODE at 31 and the Realtek jack's
    headset input at 36, with fake streams and a settings file that is never
    written to disk."""
    from windictoo import app, audio, engine
    from windictoo import config as config_mod

    names = {31: RODE, 36: REALTEK}
    monkeypatch.setattr(engine, "make", lambda cfg, spec: object())
    monkeypatch.setattr(config_mod.Config, "save", lambda self: None)
    monkeypatch.setattr(audio, "_reread_devices", lambda: None)
    monkeypatch.setattr(audio, "input_devices", lambda: sorted(names.items()))
    monkeypatch.setattr(audio, "_preferred_input_device", lambda: default)
    monkeypatch.setattr(audio, "_device_name", lambda d: names.get(d, "default"))

    class FakeStream:
        def start(self): pass
        def stop(self): pass
        def close(self): pass

    opened = []

    def make(device, rate):
        opened.append(device)
        return FakeStream()

    dictation = app.Dictation(Config(input_device_name=chosen, mic_mode="on_demand",
                                     preroll_ms=0, tail_ms=0))
    dictation.recorder._make_stream = make
    # Going back to idle clears the message, so keep each one as it was shown.
    shown = []

    def reset_later():
        shown.append(dictation.message)
        dictation._set_state(app.State.IDLE)

    monkeypatch.setattr(dictation, "_reset_later", reset_later)
    dictation.shown = shown
    return dictation, opened


def _hold(dictation, level):
    """One press of the hotkey during which the microphone delivers `level`."""
    import time

    from windictoo import audio

    dictation.start()
    rec = dictation.recorder
    with rec._lock:
        rec._chunks = [np.full(audio.SAMPLE_RATE, level, dtype=np.float32)]
    rec._hold_started = time.monotonic() - 1.0
    dictation.stop_and_process()


def test_a_chosen_microphone_that_hears_nothing_gives_way_to_the_default(monkeypatch):
    """05.10.2026: the chosen microphone was a phantom "Headset Microphone
    (Realtek)" that the combo jack shows for a while after boot with headphones
    plugged in. It sent a noise floor - not exact zeros, so the 1.8.5 rule never
    fired - while the user spoke into a RODE, the Windows default. It took two
    restarts. Two unheard holds on the chosen device must now drop the choice and
    move to the default, and each hold must say which microphone was listened to.
    """
    dictation, opened = _two_microphones(monkeypatch, chosen=REALTEK)

    _hold(dictation, 0.001)  # a noise floor: nobody is speaking into this one
    assert opened[-1] == 36
    assert dictation.cfg.input_device_name == REALTEK, "one hold is not enough"
    assert dictation.shown[-1] == i18n.t("app.mic_silent_named", device=REALTEK)

    _hold(dictation, 0.001)
    assert dictation.cfg.input_device_name is None, "the choice must be dropped"
    assert dictation.shown[-1] == i18n.t("app.mic_switched_to_default", device=REALTEK)

    dictation.start()
    assert opened[-1] == 31, f"the next hold must open the default, opened {opened}"
    dictation.cancel()


def test_a_quiet_room_on_the_default_microphone_is_not_given_up_on(monkeypatch):
    """When the chosen microphone *is* the Windows default, silence means a quiet
    room, and there is nowhere better to go anyway: the choice stays."""
    dictation, opened = _two_microphones(monkeypatch, chosen=RODE, default=31)
    for _ in range(3):
        _hold(dictation, 0.001)
    assert dictation.cfg.input_device_name == RODE
    assert all(d == 31 for d in opened)


def test_an_unchosen_microphone_is_not_given_up_on_for_a_quiet_room(monkeypatch):
    """Without a choice the recorder is already on the default; a noise floor
    there is not a reason to wander off to some other input."""
    from windictoo import audio

    dictation, opened = _two_microphones(monkeypatch, chosen=None, default=31)
    for _ in range(3):
        _hold(dictation, 0.001)
    assert not dictation.recorder._silent_devices
    assert all(d == 31 for d in opened)


def test_a_tray_tooltip_never_exceeds_what_windows_allows():
    """05.10.2026: the message naming the microphone made the tooltip 131 units
    long, pystray raised "string too long (131, maximum length 128)", and the
    tray stopped showing state. Every tooltip has to fit, short ones untouched."""
    from windictoo.tray import fit_tooltip

    msg = i18n.t("app.mic_switched_to_default", device="Headset Microphone (Realtek(R) Audio)")
    long_tip = "WinDictoo — " + i18n.t("tray.error") + ": " + msg
    for tip in (long_tip, "x" * 500, "😀" * 100):
        fitted = fit_tooltip(tip)
        assert len(fitted.encode("utf-16-le")) // 2 <= 127, fitted
        assert fitted.endswith("…")
    assert fit_tooltip("WinDictoo — ready") == "WinDictoo — ready"


def test_split_uninstall_command():
    from windictoo import oldversions

    assert oldversions._split_uninstall_command(
        r'"C:\Users\me\AppData\Local\Programs\VoxWin\unins000.exe"'
    ) == [r"C:\Users\me\AppData\Local\Programs\VoxWin\unins000.exe"]
    assert oldversions._split_uninstall_command(
        r'"C:\Program Files\App\unins000.exe" /SILENT'
    ) == [r"C:\Program Files\App\unins000.exe", "/SILENT"]


def test_find_old_installs_never_raises():
    from windictoo import oldversions

    # This machine has no VoxWin/WnDic leftovers right now, but the real
    # point is that a missing registry key must return [], never raise.
    assert oldversions.find_old_installs() == []


def test_purge_stale_autostart_entries_never_raises():
    from windictoo import oldversions

    # No leftover Run-key values under old names on this machine either —
    # the point is a missing value must be swallowed, never raise.
    oldversions.purge_stale_autostart_entries()


def test_remove_legacy_startup_shortcut_never_raises():
    from windictoo import autostart

    # No leftover Startup-folder shortcut on this machine — must be a no-op,
    # never raise.
    autostart.remove_legacy_startup_shortcut()


def test_update_is_newer():
    assert update.is_newer("1.4.0", "1.3.0") is True
    assert update.is_newer("v1.4.0", "1.3.0") is True  # tolerate a "v" prefix
    assert update.is_newer("1.3.0", "1.3.0") is False
    assert update.is_newer("1.2.9", "1.3.0") is False
    assert update.is_newer("1.3.0", "1.3") is True  # missing patch counts as .0
    assert update.is_newer("garbage", "1.3.0") is False  # never crash on a bad tag


def test_update_prefers_setup_installer_asset():
    setup = {"name": "WinDictoo-Setup-1.7.3.exe"}
    portable = {"name": "WinDictoo-1.7.3-portable.exe"}
    zip_ = {"name": "WinDictoo-1.7.3-win64.zip"}
    # The installer wins regardless of asset order in the release.
    assert update._pick_asset([zip_, portable, setup]) is setup
    # Without an installer any exe will do; a zip alone is not runnable.
    assert update._pick_asset([zip_, portable]) is portable
    assert update._pick_asset([zip_]) is None


def test_update_check_never_raises_when_offline():
    # Port 1 is not a routable API endpoint; this must fail closed (None),
    # not raise — an update check must never be able to break startup.
    from windictoo import update as update_module

    original = update_module._API_URL
    update_module._API_URL = "http://127.0.0.1:1/releases/latest"
    try:
        assert update.check_for_update("1.0.0") is None
    finally:
        update_module._API_URL = original


def test_detect_system_language_is_always_supported():
    from windictoo.config import _SUPPORTED_LANGS, _detect_system_language

    # Whatever this machine's locale resolves to, it must be one of the
    # codes the language picker actually offers — never raise, never return
    # something gui.LANGS has no entry for.
    assert _detect_system_language() in _SUPPORTED_LANGS


def test_config_language_default_factory_is_overridable():
    # A brand-new Config() gets the detected system language, but an
    # existing saved value (what Config.load() passes explicitly) must
    # always win — this is the whole point of using default_factory here.
    assert Config(language="ru").language == "ru"
    assert Config().language in {"en", "ru", "de", "fr", "es", "zh", "tr", "hy"}


def test_config_ui_language_is_independent_of_language():
    # The interface language and the speech-recognition language are
    # deliberately separate settings — changing one must never move the other.
    cfg = Config(language="ru", ui_language="en")
    assert cfg.language == "ru"
    assert cfg.ui_language == "en"
    assert Config().ui_language in {"en", "ru", "de", "fr", "es", "zh", "tr", "hy"}


def test_every_palette_is_readable():
    """Guards the palette-level half of the contrast problem: a label placed
    on ACCENT must clear WCAG AA-large in *every* theme. choc-gold shipped
    with white-on-gold at 2.85:1 and geek-black had text at 1.06:1 on its
    neon accent — both unreadable, both invisible to a test that only looked
    at one theme."""
    from windictoo import theme

    bad = []
    for key, pal in theme.PALETTES.items():
        checks = [
            ("ON_ACCENT on ACCENT", pal["ON_ACCENT"], pal["ACCENT"]),
            ("TEXT on BG", pal["TEXT"], pal["BG"]),
            ("TEXT on CARD", pal["TEXT"], pal["CARD"]),
            ("TEXT on CARD_HI", pal["TEXT"], pal["CARD_HI"]),
            ("MUTED on CARD", pal["MUTED"], pal["CARD"]),
        ]
        for label, fg, bg in checks:
            ratio = theme.contrast_ratio(fg, bg)
            if ratio < theme.AA_LARGE:
                bad.append(f"{key}: {label} = {ratio:.2f}:1 ({fg} on {bg})")
    assert not bad, "unreadable colour pairs:\n  " + "\n  ".join(bad)


def test_readable_on_prefers_brand_colour_then_falls_back():
    from windictoo import theme

    # Keeps the on-brand choice when it is legible...
    assert theme.readable_on("#000000", "#39ff14", "#ffffff") == "#39ff14"
    # ...and refuses it when it is not, falling through to the safe option.
    assert theme.readable_on("#39ff14", "#3aff15", "#000000") == "#000000"
    # Never returns nothing, even when handed junk.
    assert theme.readable_on("#ffffff", "not-a-colour").startswith("#")


def test_i18n_every_key_covers_all_eight_languages():
    from windictoo import i18n

    incomplete = {k: sorted(set(i18n.SUPPORTED) - v.keys()) for k, v in i18n.STRINGS.items()
                  if set(v.keys()) != set(i18n.SUPPORTED)}
    assert incomplete == {}, f"keys missing translations: {incomplete}"


def test_i18n_t_formats_and_falls_back():
    from windictoo import i18n

    i18n.set_language("de")
    assert i18n.t("common.later") == "Später"
    assert i18n.t("common.error_with", error="boom") == "Fehler: boom"
    assert i18n.t("no.such.key") == "no.such.key"  # never raises, never blank
    i18n.set_language("ru")  # restore default for any test relying on it


def test_a_stuck_tray_icon_does_not_hold_up_the_pill(monkeypatch):
    """31.12.2026: every state change makes pystray write an .ico file, Windows
    let that wait for 10 s and more, and the pill went on saying "recognising"
    although the text had long been typed."""
    import threading
    import time

    from windictoo.app import Dictation, State
    from windictoo.tray import Tray

    dictation = Dictation(Config())
    shown = []
    dictation.on_state_change = shown.append
    tray = Tray(dictation, on_show=lambda: None, on_settings=lambda: None, on_quit=lambda: None)
    stuck, drawn = threading.Event(), []

    def draw(state):
        drawn.append(state)
        assert stuck.wait(10)

    monkeypatch.setattr(tray, "_draw", draw)
    try:
        states = [State.RECORDING, State.TRANSCRIBING, State.INSERTING, State.DONE]
        for state in states:
            dictation._set_state(state)
        deadline = time.monotonic() + 2
        while len(shown) < len(states) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert shown == states
    finally:
        stuck.set()
    # Once it is moving again the icon goes straight to what is true now.
    deadline = time.monotonic() + 2
    while drawn[-1] is not State.DONE and time.monotonic() < deadline:
        time.sleep(0.01)
    assert drawn[-1] is State.DONE
    assert len(drawn) <= 3


def test_i18n_state_and_tray_labels_cover_every_state():
    from windictoo import i18n
    from windictoo.app import State

    for state in State:
        assert i18n.state_label(state) != f"state.{state}"  # resolved, not a raw key
        assert i18n.tray_label(state) != f"tray.{state}"


# --- integration ------------------------------------------------------------

PHRASE_RU = "Это проверка распознавания речи"


def _synthesize(text: str, out: Path, voice_hint: str = "RU") -> bool:
    """Speak `text` to a WAV via SAPI. False when no matching voice exists."""
    ps = f"""
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$v = $s.GetInstalledVoices() | Where-Object {{ $_.VoiceInfo.Culture.Name -like "*{voice_hint}*" }} | Select-Object -First 1
if ($null -eq $v) {{ Write-Output "NOVOICE"; exit 0 }}
$s.SelectVoice($v.VoiceInfo.Name)
$s.SetOutputToWaveFile("{out.as_posix()}")
$s.Speak("{text}")
$s.Dispose()
Write-Output "OK"
"""
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True,
        text=True,
        timeout=120,
    )
    return "OK" in r.stdout and out.exists()


def _load_wav_16k_mono(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        rate = w.getframerate()
        n = w.getnframes()
        raw = w.readframes(n)
        channels = w.getnchannels()
    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    if rate != 16000:  # linear resample is good enough for a smoke test
        idx = np.linspace(0, len(audio) - 1, int(len(audio) * 16000 / rate))
        audio = np.interp(idx, np.arange(len(audio)), audio).astype(np.float32)
    return audio


def test_sendinput_struct_size():
    """The INPUT union must be 40 bytes on x64, else SendInput rejects it.

    (Regression guard: an undersized union made SendInput fail with error 87,
    so the "type" insertion never worked. The live end-to-end proof that text
    lands in a focused field lives in tests/smoke_type.py.)
    """
    import ctypes

    from windictoo import insert

    expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    assert ctypes.sizeof(insert._INPUT) == expected


@pytest.fixture(scope="module")
def typing_sandbox():
    """A focused window that receives test keystrokes.

    type_unicode() drives the real SendInput API, so it types into whatever
    window currently has focus. Without this sandbox a plain `pytest` run
    dumps the sample text straight into whatever the developer happened to
    have open — a document, a chat, an editor. Owning the focused window
    contains it, and lets us assert the text actually arrived instead of
    only that the call returned True.

    Module-scoped on purpose: Tk cannot reliably re-initialise after a root
    is destroyed inside the same process (the second Tk() fails with
    "Can't find a usable init.tcl"), so every typing test shares one root.
    """
    import tkinter as tk

    root = tk.Tk()
    root.title("windictoo typing sandbox")
    root.geometry("420x90+60+60")
    entry = tk.Entry(root, width=64)
    entry.pack(fill="both", expand=True, padx=8, pady=8)
    root.update()
    root.lift()
    root.focus_force()
    entry.focus_force()
    root.update()
    try:
        yield root, entry
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass


def _own_the_foreground(root, entry, attempts: int = 20) -> bool:
    """Take real OS foreground focus, and confirm Windows agrees.

    SendInput delivers to whatever window is foreground *at that moment*.
    If the grab fails we must not type at all, or the sample text lands in
    the developer's editor/chat instead — so callers skip rather than fire
    blindly. Windows also refuses focus changes from background processes,
    hence the retry loop."""
    import ctypes
    import time

    user32 = ctypes.windll.user32
    for _ in range(attempts):
        try:
            root.deiconify()
            root.lift()
            root.focus_force()
            entry.focus_force()
            root.update()
        except Exception:  # noqa: BLE001
            return False
        our_hwnd = user32.GetAncestor(entry.winfo_id(), 2) or root.winfo_id()
        if user32.GetForegroundWindow() == our_hwnd:
            return True
        time.sleep(0.05)
    return False


def _type_and_read(root, entry, text: str, timeout: float = 3.0) -> str:
    """Send `text` into our own focused Entry and read back what arrived."""
    import time

    import pytest as _pytest

    from windictoo import insert

    if not _own_the_foreground(root, entry):
        _pytest.skip("could not take foreground focus — refusing to type into another window")

    entry.delete(0, "end")
    root.update()
    assert insert.type_unicode(text) is True, f"SendInput rejected {text!r}"

    expected = len(text)
    deadline = time.time() + timeout
    while time.time() < deadline:
        root.update()
        if len(entry.get()) >= expected:
            break
        time.sleep(0.02)
    root.update()
    return entry.get()


# A Tk Entry decodes incoming characters through the system ANSI codepage
# rather than Unicode, so "Grüße" arrives as "GrьЯe" on a Russian-locale
# Windows. That is a Tk limitation, not a defect in type_unicode (which
# encodes UTF-16 and sets KEYEVENTF_UNICODE correctly — real editors and
# browsers receive it intact). Tests therefore assert on ASCII exactly and
# on *character count* for everything else: a dropped or duplicated
# keystroke still fails, without the result depending on the machine locale.


def test_type_unicode_delivers_text_to_focused_field(typing_sandbox):
    """Real SendInput into a real focused control — the union layout,
    key-event flags and UTF-16 encoding all have to be right for anything to
    arrive at all (an undersized union once made every keystroke vanish)."""
    from windictoo import insert

    root, entry = typing_sandbox
    assert _type_and_read(root, entry, "hello world") == "hello world"
    assert len(_type_and_read(root, entry, "Привет")) == len("Привет")
    assert len(_type_and_read(root, entry, "Grüße")) == len("Grüße")

    # The surrogate-pair path still gets exercised, but Tk 8.6 cannot store
    # astral-plane characters at all, so only the call is asserted here.
    assert insert.type_unicode("😀") is True
    assert insert.type_unicode("") is True


def test_type_unicode_paces_long_text(typing_sandbox):
    """Above _PACE_THRESHOLD_CHARS (80), type_unicode batches SendInput calls
    instead of one giant burst (some legacy Win32 controls drop keystrokes
    otherwise) — every character must still arrive."""
    from windictoo import insert

    long_text = " ".join(i18n.GREETINGS) * 2
    assert len(long_text) > insert._PACE_THRESHOLD_CHARS, "sample must exercise the batching path"
    root, entry = typing_sandbox
    assert len(_type_and_read(root, entry, long_text)) == len(long_text)


def test_type_unicode_while_the_next_dictation_is_held(typing_sandbox):
    """The hotkey for the next dictation may already be down when the last
    text goes in. Typed with Ctrl held, every letter would be a shortcut."""
    import ctypes
    import time

    from windictoo import insert

    def ctrl(up):
        event = insert._key(0xA2, up=up)
        event.ki.dwExtraInfo = 0  # as if from the keyboard
        ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(event))

    fired = []
    hk = hotkey.HotkeyListener(["ctrl", "f9"], on_press=lambda: fired.append("down"),
                               on_release=lambda: fired.append("up"), on_cancel=lambda: None)
    root, entry = typing_sandbox
    if not _own_the_foreground(root, entry):
        pytest.skip("could not take foreground focus")
    hk.start()
    hk._listener.wait()
    time.sleep(0.2)  # "ready" comes just before the hook itself
    try:
        ctrl(up=False)
        assert _type_and_read(root, entry, "hello world") == "hello world"
        assert hk._mods_vk_down(), "the listener must still see the user's Ctrl"
    finally:
        ctrl(up=True)
        hk.stop()


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="SAPI is Windows-only")
def test_transcribes_synthesized_russian_speech(tmp_path):
    wav = tmp_path / "speech.wav"
    if not _synthesize(PHRASE_RU, wav):
        pytest.skip("SKIPPED: no Russian SAPI voice installed on this machine")

    audio = _load_wav_16k_mono(wav)
    assert len(audio) / 16000 > 0.5, "synthesized audio too short"

    cfg = Config(model="small", compute_type="int8", language="ru", threads=4)
    text, lang = Transcriber(cfg).transcribe(audio)

    assert text, "transcript is empty"
    lowered = text.lower()
    hits = [w for w in ("проверка", "распознавания", "речи") if w in lowered]
    assert len(hits) >= 2, f"expected keywords, got: {text!r}"


# --------------------------------------------------- persistent mic / pre-roll


class _DummyStream:
    """Stands in for sd.InputStream: the tests drive _callback themselves."""

    def __init__(self, closed: list | None = None) -> None:
        self._closed = closed

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def close(self) -> None:
        if self._closed is not None:
            self._closed.append(self)


def _recorder(cfg, closed: list | None = None):
    from windictoo import audio

    rec = audio.Recorder(cfg)
    rec._make_stream = lambda device, rate: _DummyStream(closed)
    rec.ensure_stream(None)
    return rec


def _feed(rec, seconds: float, value: float = 0.5) -> None:
    """Push `seconds` of constant-amplitude audio through the callback."""
    n = int(seconds * 16000)
    rec._callback(np.full((n, 1), value, dtype=np.float32), n, None, None)


def test_preroll_captures_audio_from_before_the_hotkey():
    """The whole point of the persistent stream: what was said in the moment
    before the key went down is already in the buffer."""
    import time

    rec = _recorder(Config(mic_mode="on_demand", preroll_ms=400, tail_ms=0))
    _feed(rec, 0.4)  # spoken just before the user pressed the hotkey
    rec.start()
    time.sleep(0.4)  # clear MIN_DURATION, which is measured from the key
    _feed(rec, 1.0)

    out = rec.stop()
    assert len(out) / 16000 == pytest.approx(1.4, abs=0.05), (
        "pre-roll audio was dropped instead of prepended"
    )


def test_a_tap_is_still_too_short_even_with_a_full_preroll():
    """Regression guard for the pre-roll change: 'too short' used to be read
    off the buffer length, which the pre-roll now inflates to 400 ms on its
    own. It has to come from how long the key was actually held."""
    from windictoo import audio

    rec = _recorder(Config(mic_mode="on_demand", preroll_ms=400, tail_ms=0))
    _feed(rec, 0.4)  # a full ring, so the buffer alone looks like real speech
    rec.start()

    with pytest.raises(audio.EmptyRecording) as exc:
        rec.stop()
    assert exc.value.reason == "short"


def test_preroll_ring_stays_bounded():
    """It runs for as long as the app does; it must not grow."""
    rec = _recorder(Config(preroll_ms=400))
    for _ in range(50):  # five seconds through a 0.4 s window
        _feed(rec, 0.1)

    budget = 400 * 16000 // 1000
    assert rec._ring_samples >= budget, "the window is not being kept full"
    assert rec._ring_samples < budget + 2 * 1024, "the ring buffer is growing"
    assert rec._ring_samples == sum(len(b) for b in rec._ring), "sample count drifted"


def test_a_stream_that_stopped_delivering_is_reopened():
    """Seen in the wild: after several model switches in a row the WASAPI
    stream stayed open and error-free while its callback never fired again.
    Two dictations captured zero samples, were reported as silent, and the
    recognition model got the blame. While the stream was opened per
    dictation this could not persist; a long-lived one has to notice."""
    import time

    closed: list = []
    rec = _recorder(Config(mic_mode="lazy", preroll_ms=400, tail_ms=0), closed)
    _feed(rec, 0.1)  # alive...
    rec._last_block_at = time.monotonic() - 5.0  # ...and then it went quiet
    assert rec._stream_is_dead()

    previous = rec._stream
    rec.start()
    assert rec._stream is not previous, "a dead stream must be replaced"
    assert rec._wait_closed(2.0)
    assert closed, "the dead stream must actually be closed"
    assert not rec._stream_is_dead(), "a fresh stream must not look dead"


def test_capturing_nothing_at_all_drops_the_stream():
    """Zero samples is not 'the room was quiet' — the device failed. Keeping
    that stream would lose the next dictation to it as well."""
    import time

    from windictoo import audio

    closed: list = []
    rec = _recorder(Config(mic_mode="lazy", preroll_ms=0, tail_ms=0), closed)
    rec.start()
    rec._hold_started = time.monotonic() - 2.0  # a real hold, not a mis-tap

    with pytest.raises(audio.EmptyRecording) as exc:
        rec.stop()
    assert exc.value.reason == "silent"
    assert rec._wait_closed(2.0)
    assert rec._stream is None and closed, "a stream that gave nothing must go"


def test_release_mid_recording_leaves_no_half_state():
    """A model switch releases the microphone. If that lands while something
    is recording, the recording is lost — but the recorder must not be left
    marked as recording with no device behind it."""
    closed: list = []
    rec = _recorder(Config(mic_mode="lazy", preroll_ms=0, tail_ms=0), closed)
    rec.start()
    _feed(rec, 0.5)
    assert rec.is_recording

    rec.release()
    assert rec.is_recording is False
    assert rec._stream is None and closed
    assert rec._chunks == [], "the abandoned audio must not linger"


def test_lazy_mode_keeps_the_stream_but_still_releases_it():
    import time

    closed: list = []
    rec = _recorder(Config(mic_mode="lazy", mic_idle_close_sec=30, tail_ms=0), closed)
    _feed(rec, 0.1)
    rec.start()
    time.sleep(0.4)
    _feed(rec, 0.5)
    rec.stop()

    assert rec._stream is not None, "lazy mode must keep the device warm"
    assert not closed
    rec.release()
    assert rec._stream is None and closed, "release() must close the device"
    assert rec._release_timer is None, "the pending close timer must be cancelled"


def test_a_microphone_slow_to_close_holds_up_nothing(monkeypatch):
    """Windows took 3 to 24 s to close the microphone in 4 of 273 dictations
    (28.-30.12.2026): the text came that much later, and presses in between
    recorded nothing."""
    import threading
    import time

    from windictoo import audio

    rereads, streams, let_go = [], [], threading.Event()
    monkeypatch.setattr(audio, "_reread_devices", lambda: rereads.append(1))
    monkeypatch.setattr(audio.sd, "query_devices", lambda *a, **k: [])

    class Stream:
        def __init__(self, callback, **_):
            self.deliver = lambda v: callback(np.full((16000, 1), v, dtype=np.float32), 16000, None, None)
            self.closed = False
            streams.append(self)

        def start(self):
            pass

        def stop(self):
            if self is streams[0]:
                let_go.wait(10)

        def close(self):
            self.closed = True

    monkeypatch.setattr(audio.sd, "InputStream", Stream)
    rec = audio.Recorder(Config(mic_mode="on_demand", tail_ms=0))
    rec.start()
    rec._hold_started -= 1.0
    streams[0].deliver(0.25)
    began = time.monotonic()
    assert rec.stop().max() == pytest.approx(0.25), "the recording must not wait for the device"
    assert time.monotonic() - began < 0.3

    known = len(rereads)
    rec.start()
    assert time.monotonic() - began < 1.5
    assert len(rereads) == known, "re-reading the devices would tear down the stream being closed"
    rec._hold_started -= 1.0
    streams[0].deliver(0.9)  # the old stream is still running
    streams[1].deliver(0.5)
    assert rec.stop().max() == pytest.approx(0.5), "the old stream leaked into the new recording"

    let_go.set()
    assert rec._wait_closed(2.0) and all(s.closed for s in streams)
    rec.start()
    assert len(rereads) == known + 1
    rec.release()


# -------------------------------------------------------- model download progress


def test_model_dir_follows_the_huggingface_layout():
    """Progress is measured off disk, so the path has to be right."""
    from windictoo import engine

    assert engine.model_dir(engine.spec("gigaam-v3-ru")).name == \
        "models--istupakov--gigaam-v3-onnx"
    assert engine.model_dir(engine.spec("small")).name == \
        "models--Systran--faster-whisper-small"


def test_bytes_on_disk_is_zero_before_anything_is_downloaded(tmp_path, monkeypatch):
    from windictoo import engine

    monkeypatch.setattr(engine, "ONNX_MODELS_DIR", tmp_path / "absent")
    assert engine.bytes_on_disk(engine.spec("gigaam-v3-ru")) == 0
    assert engine.download_fraction(engine.spec("gigaam-v3-ru")) == 0.0


def test_download_fraction_never_exceeds_one(monkeypatch):
    """A directory can hold more than we expect — an earlier download of a
    different quantisation, say — and a progress bar past 100% looks broken."""
    from windictoo import engine

    monkeypatch.setattr(engine, "bytes_on_disk", lambda m: 10 ** 12)
    assert engine.download_fraction(engine.spec("small")) == 1.0


def test_progress_is_published_while_loading_and_cleared_afterwards(monkeypatch):
    """Without this the app sits silent for minutes on a first run and reads
    as frozen — which is exactly what users reported."""
    import threading
    import time

    from windictoo import engine as engine_mod

    monkeypatch.setattr(engine_mod, "bytes_on_disk", lambda m: 100_000_000)

    class SlowEngine:
        def load(self):
            time.sleep(0.9)  # long enough for the 0.3 s watcher to tick

        def transcribe(self, audio):
            raise AssertionError("not used here")

    transcriber = Transcriber(Config(model="small"))
    transcriber._engine = SlowEngine()

    worker = threading.Thread(target=transcriber.load)
    worker.start()
    time.sleep(0.5)
    mid_load = transcriber.progress
    worker.join(timeout=10)

    assert mid_load is not None, "no progress was published during the load"
    done_mb, total_mb = mid_load
    assert done_mb == pytest.approx(100.0, abs=1.0)
    assert total_mb == 485.0, "total should come from the catalogue"
    assert transcriber.progress is None, "progress must be cleared when done"
    assert transcriber.is_loaded


# ----------------------------------------------------------- update asset choice


def test_installer_asset_name_sorts_ahead_of_any_other_exe():
    """The rescue for builds up to 1.7.3 rests entirely on this ordering.

    Those builds took the first .exe the API returned, and GitHub returns
    assets sorted by name compared without regard to case. Under the old
    naming "WinDictoo-1.7.4-portable.exe" beat "WinDictoo-Setup-1.7.4.exe" —
    a digit sorts ahead of any letter — so they downloaded the portable copy,
    ran it, installed nothing, and offered the same update again forever.
    """
    names = ["WinDictoo-1.8.0-win64.zip", "WinDictoo-1.8.0-portable.exe",
             "WinDictoo-1.8.0-Installer.exe"]
    first_exe = sorted((n for n in names if n.lower().endswith(".exe")), key=str.lower)[0]
    assert first_exe == "WinDictoo-1.8.0-Installer.exe"


def test_installer_is_preferred_over_any_other_exe():
    picked = update._pick_asset([
        {"name": "WinDictoo-1.8.0-portable.exe"},
        {"name": "WinDictoo-1.8.0-Installer.exe"},
        {"name": "WinDictoo-1.8.0-win64.zip"},
    ])
    assert picked["name"] == "WinDictoo-1.8.0-Installer.exe"

    # The older "Setup" wording must keep working — releases up to 1.8.0 use it.
    legacy = update._pick_asset([
        {"name": "WinDictoo-1.7.4-portable.exe"},
        {"name": "WinDictoo-Setup-1.7.4.exe"},
    ])
    assert legacy["name"] == "WinDictoo-Setup-1.7.4.exe"


def test_no_exe_at_all_is_not_a_crash():
    assert update._pick_asset([{"name": "WinDictoo-1.8.0-win64.zip"}]) is None
    assert update._pick_asset([]) is None


# ------------------------------------------------ refinement: privacy & reasoning


def test_cloud_models_are_recognised():
    assert refine.is_cloud_model("glm-5.2:cloud")
    assert refine.is_cloud_model("  GPT-OSS:Cloud  ")
    assert not refine.is_cloud_model("qwen2.5:3b")
    assert not refine.is_cloud_model("cloudy-model:latest")


def test_cloud_model_is_refused_without_sending_anything(monkeypatch):
    """The loopback check cannot catch this: Ollama accepts a ':cloud' model
    on 127.0.0.1 and forwards it to its own servers. So the transcript must
    never reach the socket in the first place."""
    def explode(*a, **k):
        raise AssertionError("a request was made for a cloud model")

    monkeypatch.setattr(refine.httpx, "Client", explode)

    out, fell_back = refine.refine(
        "секретный текст", "http://127.0.0.1:11434", "glm-5.2:cloud", 20.0
    )
    assert out == "секретный текст" and fell_back is True


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise refine.httpx.HTTPStatusError(
                f"HTTP {self.status_code}", request=None, response=None
            )

    def json(self):
        return self._payload


def _fake_ollama(monkeypatch, responses):
    """Swap httpx.Client for one serving `responses`; returns the sent payloads."""
    sent: list[dict] = []
    queue = list(responses)

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json):
            sent.append(json)
            return queue.pop(0)

    monkeypatch.setattr(refine.httpx, "Client", lambda **kw: _FakeClient())
    return sent


def test_reasoning_is_switched_off_in_the_request(monkeypatch):
    """Measured against qwen3.6: with reasoning left on, the model spent all
    256 tokens narrating and returned an empty answer; with think=false it
    answered correctly in 12."""
    sent = _fake_ollama(monkeypatch, [
        _FakeResponse({"message": {"content": "Привет, как дела?"}}),
    ])

    out, fell = refine.refine("привет как дела", "http://127.0.0.1:11434", "qwen3:8b", 20.0)
    assert fell is False and out == "Привет, как дела?"
    assert sent[0]["think"] is False, "reasoning must be requested off"


def test_older_server_rejecting_think_is_retried_plainly(monkeypatch):
    """Not every Ollama build knows the key; refinement must not be lost to it."""
    sent = _fake_ollama(monkeypatch, [
        _FakeResponse({"error": "unknown field"}, status=400),
        _FakeResponse({"message": {"content": "Привет, как дела?"}}),
    ])

    out, fell = refine.refine("привет как дела", "http://127.0.0.1:11434", "old:1b", 20.0)
    assert fell is False and out == "Привет, как дела?"
    assert sent[0]["think"] is False and "think" not in sent[1]


def test_reasoning_only_reply_falls_back(monkeypatch):
    """The exact qwen3.6 failure: everything in "thinking", nothing in
    "content". Must fall back to the transcript, not paste an empty string."""
    _fake_ollama(monkeypatch, [
        _FakeResponse({"message": {"content": "", "thinking": "Let me consider…"}}),
    ])

    out, fell = refine.refine("привет как дела", "http://127.0.0.1:11434", "qwen3:8b", 20.0)
    assert fell is True and out == "привет как дела"


def test_reasoning_narration_is_stripped():
    assert refine.strip_reasoning("<think>Hmm, what do they mean?</think>Привет, мир.") \
        == "Привет, мир."
    assert refine.strip_reasoning("<THINKING>a</THINKING> Text") == "Text"
    # Ran out of tokens mid-thought: no answer ever arrived, so nothing is
    # usable — better empty (which validate() rejects) than narration pasted
    # into the user's document.
    assert refine.strip_reasoning("<think>still thinking and thinking") == ""
    assert refine.strip_reasoning("Чи​стый‍ текст") == "Чистый текст"


def test_reasoning_model_reply_survives_validation():
    """Regression for the whole point of stripping: a long <think> block used
    to push the reply past validate()'s length guard, so refinement silently
    fell back on exactly the models people install first (qwen3, deepseek-r1)."""
    original = "привет как дела"
    reply = ("<think>" + "The user dictated a greeting. " * 30 + "</think>"
             + "Привет, как дела?")
    assert refine.validate(original, reply)[0] is False, "test premise: raw reply is rejected"
    assert refine.validate(original, refine.strip_reasoning(reply))[0] is True


# ------------------------------------------------------- insertion status text


def _process(d):
    """Work one recorded second off the way the worker thread does."""
    from windictoo import app as app_mod

    session = app_mod._Session(None, 0)
    session.audio = np.zeros(16000, dtype=np.float32)
    d._pending.append(session)
    d._pipeline(session)


def test_successful_typing_does_not_claim_the_text_is_in_the_clipboard(monkeypatch):
    """Typing is the default insertion path and never touches the clipboard,
    yet every successful dictation used to end with "the text is in the
    clipboard, paste it with Ctrl+V"."""
    from windictoo import app as app_mod
    from windictoo import insert as insert_mod

    d = app_mod.Dictation(Config(refine_enabled=False))
    monkeypatch.setattr(d.transcriber, "transcribe", lambda audio: ("Привет.", "ru"))
    monkeypatch.setattr(insert_mod, "insert", lambda *a, **k: "typed")

    _process(d)
    assert d.state is app_mod.State.DONE
    assert d.message == "", f"claimed something about the clipboard: {d.message!r}"


def test_clipboard_only_still_tells_the_user_to_paste(monkeypatch):
    """The hint is right in the one case it was written for: the text reached
    the clipboard but the synthetic Ctrl+V did not land."""
    from windictoo import app as app_mod
    from windictoo import insert as insert_mod

    d = app_mod.Dictation(Config(refine_enabled=False))
    monkeypatch.setattr(d.transcriber, "transcribe", lambda audio: ("Привет.", "ru"))
    monkeypatch.setattr(insert_mod, "insert", lambda *a, **k: "clipboard_only")

    _process(d)
    assert d.state is app_mod.State.DONE
    assert d.message == i18n.t("app.clipboard_paste_hint")


# --------------------------------------------- dictations that follow closely


class _Mic:
    """Stands in for the recorder: remembers what was asked of it, in order,
    and fails like a real one would if two recordings ever overlapped."""

    pinned_index = None
    active_device_name = "test"

    def __init__(self, open_sec=0.0, tail_sec=0.0):
        self.open_sec, self.tail_sec = open_sec, tail_sec
        self.calls, self.running, self.count = [], False, 0

    def start(self):
        import time

        time.sleep(self.open_sec)
        assert not self.running, "a recording was started inside another one"
        self.running = True
        self.count += 1
        self.calls.append("start")

    def stop(self):
        import time

        assert self.running, "stopped a recording that never started"
        time.sleep(self.tail_sec)
        self.running = False
        self.calls.append("stop")
        return np.full(16000, self.count, dtype=np.float32)

    def cancel(self):
        self.running = False
        self.calls.append("cancel")


def _dictation(monkeypatch, mic, recognise_sec=0.0):
    """A Dictation whose recogniser answers with the number of the recording,
    and the list of texts it inserted (with whether a key was held then)."""
    import time

    from windictoo import app as app_mod
    from windictoo import insert as insert_mod

    d = app_mod.Dictation(Config(refine_enabled=False))
    d.recorder = mic

    def transcribe(audio):
        time.sleep(recognise_sec)
        return f"text {int(audio[0])}", "ru"

    inserted = []
    monkeypatch.setattr(d.transcriber, "transcribe", transcribe)
    monkeypatch.setattr(insert_mod, "foreground_window", lambda: 0)
    monkeypatch.setattr(insert_mod, "insert",
                        lambda text, *a, **k: inserted.append((text, k["dictating"]())) or "typed")
    return d, inserted


def _wait_until(condition, timeout=5.0):
    import time

    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


def test_the_next_dictation_starts_while_the_last_is_still_recognised(monkeypatch):
    """Up to 1.9.0 the key did nothing until the last text was in place and a
    further 1.5 s had passed; whatever was said into it was lost."""
    from windictoo.app import State

    mic = _Mic()
    d, inserted = _dictation(monkeypatch, mic, recognise_sec=0.3)
    for _ in range(3):
        d.on_hotkey_down()
        assert d.state is State.RECORDING and mic.running, "the press was ignored"
        d.on_hotkey_up()
    assert inserted == [], "test premise: the first one is still being recognised"
    _wait_until(lambda: len(inserted) == 3)
    assert [text for text, _ in inserted] == ["text 1", "text 2", "text 3"]
    _wait_until(lambda: not d.busy)


def test_the_key_works_again_right_after_the_text_is_in(monkeypatch):
    from windictoo.app import State

    d, inserted = _dictation(monkeypatch, _Mic())
    d.on_hotkey_down()
    d.on_hotkey_up()
    _wait_until(lambda: d.state is State.DONE)
    d.on_hotkey_down()
    assert d.state is State.RECORDING
    # The "done" of the first one must not end the display of the second.
    import time

    time.sleep(1.7)
    assert d.state is State.RECORDING
    d.cancel()


def test_a_running_recording_stays_on_screen_while_the_last_one_finishes(monkeypatch):
    from windictoo.app import State

    d, inserted = _dictation(monkeypatch, _Mic(), recognise_sec=0.1)
    seen = []
    d.on_state_change = seen.append
    d.on_hotkey_down()
    d.on_hotkey_up()
    d.on_hotkey_down()
    _wait_until(lambda: inserted)
    assert inserted == [("text 1", True)], "the insertion must know a key is held"
    assert d.state is State.RECORDING
    assert seen[-1] is State.RECORDING
    d.on_hotkey_up()
    _wait_until(lambda: len(inserted) == 2)
    _wait_until(lambda: d.state is State.DONE)


def test_a_press_inside_the_tail_waits_for_it(monkeypatch):
    """The recorder records on for a moment after a release. A new press in
    that moment must get a recording of its own, not vanish into the last."""
    import threading

    mic = _Mic(tail_sec=0.2)
    d, inserted = _dictation(monkeypatch, mic)
    d.on_hotkey_down()
    up = threading.Thread(target=d.on_hotkey_up)
    up.start()
    _wait_until(lambda: d.busy)
    d.on_hotkey_down()  # returns once the microphone really runs
    assert mic.calls == ["start", "stop", "start"]
    up.join()
    d.on_hotkey_up()
    _wait_until(lambda: len(inserted) == 2)


def test_a_tap_shorter_than_the_microphone_needs_leaves_it_closed(monkeypatch):
    import threading

    mic = _Mic(open_sec=0.2)
    d, _ = _dictation(monkeypatch, mic)
    down = threading.Thread(target=d.on_hotkey_down)
    down.start()
    _wait_until(lambda: d.state.value == "recording")
    d.on_hotkey_up()
    down.join()
    assert mic.calls == ["start", "stop"] and not mic.running


def test_the_user_is_told_while_the_microphone_is_not_open_yet(monkeypatch):
    import threading

    from windictoo import app as app_mod
    from windictoo.app import State

    monkeypatch.setattr(app_mod, "MIC_LATE_SEC", 0.05)
    d, _ = _dictation(monkeypatch, _Mic(open_sec=0.4))
    down = threading.Thread(target=d.on_hotkey_down)
    down.start()
    _wait_until(lambda: d.message == i18n.t("app.mic_opening"))
    assert d.state is State.RECORDING
    down.join()
    assert d.state is State.RECORDING and d.message == "", "it is listening now"
    d.cancel()

    # Let go before it opened: nothing was recorded, and not for being short.
    from windictoo.audio import EmptyRecording

    mic = _Mic(open_sec=0.4)

    def nothing():
        raise EmptyRecording("short")

    mic.stop = nothing
    d, _ = _dictation(monkeypatch, mic)
    down = threading.Thread(target=d.on_hotkey_down)
    down.start()
    _wait_until(lambda: d.message == i18n.t("app.mic_opening"))
    d.on_hotkey_up()
    down.join()
    assert d.state is State.ERROR and d.message == i18n.t("app.mic_was_late")


def test_escape_drops_only_the_dictation_being_spoken(monkeypatch):
    from windictoo.app import State

    mic = _Mic()
    d, inserted = _dictation(monkeypatch, mic, recognise_sec=0.2)
    d.on_hotkey_down()
    d.on_hotkey_up()
    d.on_hotkey_down()
    d.cancel()
    assert mic.calls[-1] == "cancel"
    _wait_until(lambda: not d.busy)
    assert [text for text, _ in inserted] == ["text 1"]
    # With nothing being spoken, cancelling drops what is still on its way.
    d.on_hotkey_down()
    d.on_hotkey_up()
    d.cancel()
    assert d.state is State.CANCELLED and not d.busy
    import time

    time.sleep(0.4)
    assert len(inserted) == 1
    _wait_until(lambda: d.state is State.IDLE)


def test_trouble_with_an_earlier_dictation_is_told_after_the_recording(monkeypatch):
    from windictoo import insert as insert_mod
    from windictoo.app import State

    d, _ = _dictation(monkeypatch, _Mic(), recognise_sec=0.1)
    results = iter(["failed", "typed"])
    monkeypatch.setattr(insert_mod, "insert", lambda *a, **k: next(results))
    d.on_hotkey_down()
    d.on_hotkey_up()
    d.on_hotkey_down()
    _wait_until(lambda: not d.busy)
    assert d.state is State.RECORDING and d.message == ""
    d.on_hotkey_up()
    _wait_until(lambda: d.state is State.DONE)
    assert d.message == i18n.t("app.insert_failed")


def test_a_microphone_that_fails_to_open_does_not_block_the_next_press(monkeypatch):
    from windictoo.app import State

    mic = _Mic()
    d, inserted = _dictation(monkeypatch, mic)
    working = mic.start
    mic.start = lambda: (_ for _ in ()).throw(RuntimeError("busy"))
    d.on_hotkey_down()
    assert d.state is State.ERROR
    d.on_hotkey_up()
    mic.start = working
    d.on_hotkey_down()
    d.on_hotkey_up()
    _wait_until(lambda: inserted)


def test_the_window_gets_the_text_it_asked_for_and_no_other(monkeypatch):
    d, inserted = _dictation(monkeypatch, _Mic())
    shown = []
    d.start(sink=shown.append)
    d.stop_and_process()
    d.on_hotkey_down()
    d.on_hotkey_up()
    _wait_until(lambda: inserted)
    assert shown == ["text 1"] and [t for t, _ in inserted] == ["text 2"]


# --------------------------------------------------------- one key as a hotkey


def _single_key(events):
    fired = []
    hk = hotkey.HotkeyListener(
        [hotkey.SINGLE_KEY],
        on_press=lambda: fired.append("down"),
        on_release=lambda: fired.append("up"),
        on_cancel=lambda: fired.append("cancel"),
    )
    return fired, _feed_hotkey(hk, events), hk


def test_the_right_ctrl_alone_can_be_the_hotkey():
    kd, ku = 0x0100, 0x0101
    fired, suppressed, _ = _single_key(
        [(kd, 0xA3), (kd, 0xA3), (kd, 0xA3), (ku, 0xA3), (kd, 0xA2), (ku, 0xA2)])
    assert fired == ["down", "up"], "auto-repeat or the left Ctrl must not count"
    assert suppressed == [], "it is still a Ctrl to every other program"
    assert hotkey.describe([hotkey.SINGLE_KEY]) == i18n.t("hotkey.ctrl_r")


def test_a_shortcut_with_the_right_ctrl_is_not_a_dictation():
    kd, ku = 0x0100, 0x0101
    fired, _, _ = _single_key([(kd, 0xA3), (kd, 0x43), (ku, 0x43), (ku, 0xA3)])
    assert fired == ["down", "cancel"]


def test_a_key_pressed_later_does_not_end_a_long_dictation(monkeypatch):
    clock = iter([100.0, 100.0 + hotkey.SHORTCUT_SEC + 0.1])
    monkeypatch.setattr(hotkey.time, "monotonic", lambda: next(clock))
    kd, ku = 0x0100, 0x0101
    fired, _, _ = _single_key([(kd, 0xA3), (kd, 0x41), (ku, 0x41), (ku, 0xA3)])
    assert fired == ["down", "up"]


def test_our_own_key_events_never_reach_the_hotkey():
    """Text is typed with Ctrl reported as released while the user may be
    holding it for the next dictation; that must not end the recording."""
    from windictoo import insert

    fired = []
    hk = hotkey.HotkeyListener(["ctrl", "space"], on_press=lambda: fired.append("down"),
                               on_release=lambda: fired.append("up"), on_cancel=lambda: None)
    kd, ku = 0x0100, 0x0101
    _feed_hotkey(hk, [(kd, 0xA2), (kd, 0x20)])

    class Own:
        vkCode, dwExtraInfo = 0xA2, insert.OWN_EVENT

    hk._win32_filter(ku, Own)
    assert fired == ["down"]
    _feed_hotkey(hk, [(ku, 0x20)])
    assert fired == ["down", "up"]


# ----------------------------------------------------------- the status pill


def test_the_pill_fits_every_state_language_and_theme():
    from windictoo import overlay, theme
    from windictoo.app import State

    message = "app.mic_silent"
    before = i18n.get_language() if hasattr(i18n, "get_language") else "ru"
    try:
        for language in ("ru", "en", "de", "fr", "es", "zh", "tr", "hy"):
            i18n.set_language(language)
            theme.apply(list(theme.PALETTES)[len(language) % len(theme.PALETTES)])
            for state in State:
                plain = overlay.draw(overlay.View(state, i18n.state_label(state)), 1.25)
                w, h = plain.image.size
                assert w < 340 * 1.25 and h == round(overlay.HEIGHT * 1.25) + 2 * round(10 * 1.25)
                assert (plain.button is not None) == (state is State.RECORDING)
                told = overlay.draw(overlay.View(state, i18n.state_label(state), i18n.t(message)), 1.25)
                assert told.image.size[1] > h and told.image.size[0] < 400 * 1.25
    finally:
        i18n.set_language(before)
        theme.apply("dark")


def test_the_pill_is_see_through_only_around_its_shape():
    from windictoo import overlay
    from windictoo.app import State

    image = overlay.draw(overlay.View(State.RECORDING, "Слушаю…", levels=[1.0] * overlay.BARS), 1.0).image
    alpha = np.asarray(image)[..., 3]
    assert alpha[0, 0] == 0
    inside = alpha[overlay.SHADOW + 2:-overlay.SHADOW - 2, overlay.SHADOW + 20:-overlay.SHADOW - 20]
    assert (inside == 255).all()


# --------------------------------------------------- recognising while recording


def _noise(sec, rate, level):
    return (np.random.default_rng(1).standard_normal(int(sec * rate)) * level).astype(np.float32)


def _room(sec, rate=16000):
    return _noise(sec, rate, 0.0005)


def _speech(sec, rate=16000, level=0.1):
    """Noise with a short gap after every "syllable", as speech has."""
    audio = _noise(sec, rate, level)
    beat, gap = int(0.3 * rate), int(0.06 * rate)
    for i in range(beat - gap, audio.size, beat):
        audio[i:i + gap] *= 0.0005 / level
    return audio


class _Hears:
    """A recogniser that remembers how many seconds it was given each time and
    answers so that the pieces can be joined."""

    def __init__(self, model="gigaam-v4"):
        from windictoo import engine

        self.spec = engine.spec(model)
        self.heard, self.languages = [], []

    def transcribe(self, audio, language=None):
        self.heard.append(audio.size / 16000)
        self.languages.append(language)
        n = len(self.heard)
        return ("one end 1" if n == 1 else f"end {n - 1}, end {n}"), "ru"


def _speak(rate, *parts):
    """Feed `parts` to a LiveRecognition as the audio callback would, all at
    once; returns it, the recogniser and the complete recording at 16 kHz."""
    from windictoo import audio, live

    whole = np.concatenate(parts)
    blocks: list = []
    hears = _Hears()
    lr = live.LiveRecognition(hears, blocks, rate)
    for i in range(0, whole.size, 1024):
        blocks.append(whole[i:i + 1024])
    return lr, hears, audio._resample(whole, rate, 16000)


@pytest.mark.parametrize("rate", [16000, 44100, 48000])
def test_only_the_rest_is_left_when_the_key_comes_up(rate):
    lr, hears, whole = _speak(
        rate, _room(0.3, rate), _speech(22, rate), _room(0.8, rate), _speech(6, rate))
    _wait_until(lambda: hears.heard)
    text, language = lr.finish(whole)
    assert (text, language) == ("one end 1, end 2", "ru")
    first, rest = hears.heard
    assert 22.3 < first < 23.1, "the cut belongs inside the pause"
    assert abs(first + rest - 6.0 - whole.size / 16000) < 0.01, "6 s are heard twice, nothing is lost"
    assert hears.languages == [None, "ru"], "the language is not to be guessed twice"


def test_a_piece_is_joined_by_what_was_heard_across_the_cut():
    from windictoo.live import splice

    # The speaker only stopped to think ...
    assert splice("Открой папку и посмотри.", "папку и посмотри, какие снимки лишние?") \
        == "Открой папку и посмотри, какие снимки лишние?"
    # ... or really did finish.
    assert splice("Всё готово.", "Ну всё готово. Поехали.") == "Всё готово. Поехали."
    # A dash of its own stays with its word.
    assert splice("Вот это так.", "это так — просто") == "Вот это так — просто"
    # Nothing new was said.
    assert splice("Раз два три.", "два три.") == "Раз два три."
    # Not found, or found twice: do not guess.
    assert splice("Раз два.", "что-то другое") is None
    assert splice("да да.", "да да да") is None
    assert splice("Да.", "да") is None


def test_a_short_dictation_is_recognised_in_one_piece():
    lr, hears, whole = _speak(16000, _speech(6), _room(1.0), _speech(5))
    import time

    time.sleep(0.6)
    assert lr.finish(whole)[0] == "one end 1"
    assert hears.heard == [whole.size / 16000]


def test_whisper_gets_pieces_that_fill_its_window():
    from windictoo import live

    parts = [_speech(10), _room(1.0)] * 4
    blocks = [np.concatenate(parts)]
    small = live.PauseFinder(16000, live.PIECE_SEC)
    big = live.PauseFinder(16000, live.WHISPER_PIECE_SEC)
    steps = np.array_split(blocks[0], 176)
    assert len([c for c in map(small.push, steps) if c]) == 4
    cuts = [c / 16000 for c in map(big.push, steps) if c]
    assert len(cuts) == 2 and all(c + live.OVERLAP_SEC < 30 for c in np.diff([0, *cuts]))


def test_words_not_heard_again_are_joined_as_they_are():
    class Deaf(_Hears):
        def transcribe(self, audio, language=None):
            super().transcribe(audio, language)
            return f"text {len(self.heard)}", "ru"

    from windictoo import live

    whole = np.concatenate([_speech(9), _room(1.0), _speech(3)])
    hears = Deaf()
    lr = live.LiveRecognition(hears, [whole], 16000)
    _wait_until(lambda: hears.heard)
    assert lr.finish(whole)[0] == "text 1 text 3"


def test_silence_after_the_last_words_is_not_recognised():
    """Given nothing but room noise the model makes a word up."""
    lr, hears, whole = _speak(16000, _speech(21), _room(1.5))
    _wait_until(lambda: hears.heard)
    assert lr.finish(whole)[0] == "one end 1"
    assert len(hears.heard) == 1


def test_a_soft_last_word_is_not_taken_for_silence():
    lr, hears, whole = _speak(16000, _speech(21), _room(1.5), _speech(0.3, level=0.0015), _room(0.3))
    _wait_until(lambda: hears.heard)
    assert lr.finish(whole)[0] == "one end 1, end 2"


def test_a_failure_on_the_way_costs_nothing():
    from windictoo import live

    class Fails(_Hears):
        def transcribe(self, audio, language=None):
            if not self.heard:
                self.heard.append(0)
                raise RuntimeError("no memory")
            return super().transcribe(audio, language)

    whole = np.concatenate([_speech(21), _room(1.0), _speech(3)])
    hears = Fails()
    lr = live.LiveRecognition(hears, [whole], 16000)
    _wait_until(lambda: hears.heard)
    lr.finish(whole)
    assert hears.heard[-1] == whole.size / 16000, "the whole dictation must be recognised instead"


def test_numpy_does_not_set_aside_memory_for_every_core():
    """749 MB on a 32-thread machine, before anything was recognised."""
    import os

    assert os.environ["OPENBLAS_NUM_THREADS"] == "1"


# ------------------------------------------------------------ engine catalogue


def test_unknown_model_id_falls_back_instead_of_raising():
    """config.json is documented as hand-editable, and a config written by a
    newer build must not brick dictation."""
    from windictoo import engine

    assert engine.spec("no-such-model").id == engine.DEFAULT_MODEL


def test_onnx_models_declare_that_they_ignore_the_language_setting():
    from windictoo import engine

    gigaam = engine.spec("gigaam-v3-ru")
    assert gigaam.honors_language is False
    assert gigaam.fixed_language == "ru"
    assert engine.spec("parakeet-v3").honors_language is False
    assert engine.spec("small").honors_language is True
    assert engine.spec("small").fixed_language is None


def test_model_catalogue_filters_by_language():
    from windictoo import engine

    armenian = {m.id for m in engine.models_for("hy")}
    assert "small" in armenian, "Whisper covers every language the app offers"
    assert "gigaam-v3-ru" not in armenian and "parakeet-v3" not in armenian

    german = {m.id for m in engine.models_for("de")}
    assert "parakeet-v3" in german and "gigaam-v3-ru" not in german
    assert "gigaam-v3-ru" in {m.id for m in engine.models_for("ru")}


# ---------------------------------------------------------------- GigaAM v4


def test_ctc_collapses_repeats_before_dropping_blanks():
    """A doubled letter is two labels with a blank between them; dropping
    blanks first would merge it into one ("каса" for "касса")."""
    from windictoo import engine

    tokens = {0: "к", 1: "а", 2: "с", 3: " "}
    blank = 9
    frames = [0, 0, 1, 2, blank, 2, 2, 1, blank, blank, 3]
    log_probs = np.full((len(frames) + 2, 10), -9.0, dtype=np.float32)
    for i, label in enumerate(frames):
        log_probs[i, label] = 0.0
    # The two padded frames past the encoded length must not be read.
    log_probs[len(frames):, 0] = 0.0
    assert engine.ctc_greedy(log_probs, len(frames), blank, tokens) == "касса "


def test_a_long_dictation_is_cut_at_its_quietest_stretch():
    from windictoo import engine

    rng = np.random.default_rng(0)
    rate = engine.SAMPLE_RATE
    audio = (rng.standard_normal(150 * rate) * 0.1).astype(np.float32)
    audio[90 * rate: 91 * rate] = 0.0  # the pause between two sentences
    pieces = engine.split_long(audio)
    assert len(pieces) == 2
    assert 90 * rate <= pieces[0].size <= 91 * rate
    assert all(p.size <= 120 * rate for p in pieces)
    assert np.array_equal(np.concatenate(pieces), audio), "nothing lost, nothing repeated"


def test_an_ordinary_dictation_is_recognised_in_one_pass():
    from windictoo import engine

    audio = np.zeros(119 * engine.SAMPLE_RATE, dtype=np.float32)
    assert len(engine.split_long(audio)) == 1


def test_a_pinned_model_is_found_without_a_main_ref(tmp_path, monkeypatch):
    """Fetching by commit writes no refs/main; is_on_disk used to read only
    that, and would have called a complete download missing."""
    from windictoo import engine

    monkeypatch.setattr(engine, "ONNX_MODELS_DIR", tmp_path)
    spec = engine.ModelSpec("pinned", engine.CTC, "pkg", "Pinned", 1, "someone/pinned",
                            ("ru",), False, revision="abc123", files=("pkg/model.int8.onnx",))
    package = engine.model_dir(spec) / "snapshots" / "abc123" / "pkg"
    package.mkdir(parents=True)
    (package / "model.int8.onnx").write_bytes(b"\0" * 600_000)
    assert engine.snapshot_dir(spec) == package.parent
    assert engine.is_on_disk(spec)


def test_gigaam_v4_is_pinned_and_handles_russian_and_english():
    from windictoo import engine

    v4 = engine.spec("gigaam-v4")
    assert v4.engine == engine.CTC
    assert v4.revision and len(v4.revision) == 40, "a third-party export must stay pinned"
    assert v4.supports("ru") and v4.supports("en") and not v4.supports("de")
    assert v4.honors_language is False
    assert {f.split("/")[-1] for f in v4.files} == {
        "preprocessor.onnx", "model.int8.onnx", "tokens.txt"}


def test_every_successor_exists_and_says_why_it_is_better():
    from windictoo import engine, model_updates

    ids = {m.id for m in engine.MODELS}
    for m in engine.MODELS:
        if m.successor is None:
            continue
        assert m.successor in ids and m.successor != m.id
        key = f"mdl.why.{m.successor}"
        assert key in i18n.STRINGS, f"{key} missing: the offer dialog would show the raw key"
        # No chains back to itself: an offer must lead somewhere new.
        seen, step = {m.id}, model_updates.successor_of(m)
        while step is not None:
            assert step.id not in seen
            seen.add(step.id)
            step = model_updates.successor_of(step)


def test_one_model_serves_russian_and_german():
    from windictoo import engine, onboarding

    multi = engine.spec("gigaam-multi-v2")
    assert multi.revision, "a third party's export stays on the files that were checked"
    assert all(multi.supports(lang) for lang in ("ru", "de", "en", "fr", "es", "hy"))
    assert not multi.supports("tr") and not multi.supports("zh")
    # Nothing else but Whisper knows Armenian; for the rest it is not the default.
    assert onboarding._models("hy")[0][1] == "gigaam-multi-v2"
    assert onboarding._models("de")[0][1] == "parakeet-v3"


def test_the_wizard_recommends_gigaam_v4_for_russian_only():
    from windictoo import onboarding

    assert onboarding._models("ru")[0][1] == "gigaam-v4"
    assert onboarding._models("en")[0][1] == "parakeet-v3"
    assert "gigaam-v4" not in {mid for _, mid in onboarding._models("de")}


def test_a_two_language_model_is_labelled_with_its_codes():
    from windictoo import engine
    from windictoo.gui import model_label

    assert "RU/EN" in model_label(engine.spec("gigaam-v4"))


# ------------------------------------------------------------- model updates


class _NoNetwork:
    def model_info(self, *a, **k):
        raise AssertionError("this check must not need the network")


class _Sibling:
    def __init__(self, name: str, ident: str, lfs: bool = False) -> None:
        self.rfilename = name
        self.blob_id = None if lfs else ident
        self.lfs = type("L", (), {"sha256": ident})() if lfs else None


class _Hub:
    """model_info for two revisions of one repository."""

    def __init__(self, main_sha: str, revisions: dict[str, list[_Sibling]]) -> None:
        self.main_sha = main_sha
        self.revisions = revisions
        self.calls: list[str | None] = []

    def model_info(self, repo, revision=None, files_metadata=False):
        self.calls.append(revision)
        sha = revision or self.main_sha
        if sha not in self.revisions:
            from huggingface_hub.errors import RevisionNotFoundError
            raise RevisionNotFoundError("gone")
        return type("Info", (), {"sha": sha, "siblings": self.revisions[sha]})()


def _installed(tmp_path, monkeypatch, files: dict[str, bytes], sha: str = "old"):
    """A Whisper-style model on disk at revision `sha`."""
    from windictoo import engine

    monkeypatch.setattr(engine, "MODELS_DIR", tmp_path)
    spec = engine.spec("small")
    root = engine.model_dir(spec)
    (root / "refs").mkdir(parents=True)
    (root / "refs" / "main").write_text(sha)
    for name, data in files.items():
        path = root / "snapshots" / sha / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    monkeypatch.setattr(engine, "is_on_disk", lambda m: True)
    return spec


def _dry_run(monkeypatch, sizes: dict[str, int]):
    import huggingface_hub

    def fake(repo, **kwargs):
        assert kwargs.get("dry_run"), "the check must never download for real"
        return [type("I", (), {"file_size": sizes[f], "will_download": True})()
                for f in kwargs["allow_patterns"]]

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake)


def test_gigaam_v3_is_offered_v4_without_asking_the_network(monkeypatch):
    from windictoo import engine, model_updates

    monkeypatch.setattr(engine, "is_on_disk", lambda m: False)
    offer = model_updates.find_offer(engine.spec("gigaam-v3-ru"), [], api=_NoNetwork())
    assert offer is not None and offer.kind == "switch"
    assert offer.target.id == "gigaam-v4"
    assert offer.size_bytes == engine.spec("gigaam-v4").size_mb * 1_000_000


def test_a_dismissed_successor_stays_quiet_until_asked(monkeypatch):
    from windictoo import engine, model_updates

    monkeypatch.setattr(engine, "is_on_disk", lambda m: True)
    v3 = engine.spec("gigaam-v3-ru")
    # Dismissed, and nothing else to offer: v3 has no newer revision here.
    monkeypatch.setattr(model_updates, "check_revision", lambda m, api=None: None)
    assert model_updates.find_offer(v3, ["gigaam-v4"]) is None
    forced = model_updates.find_offer(v3, ["gigaam-v4"], force=True)
    assert forced is not None and forced.target.id == "gigaam-v4"
    assert forced.size_bytes == 0, "already downloaded: nothing to fetch"


def test_a_new_revision_that_changes_the_weights_is_offered(tmp_path, monkeypatch):
    from windictoo import model_updates

    spec = _installed(tmp_path, monkeypatch, {"config.json": b"{}", "model.bin": b"w"})
    hub = _Hub("new", {
        "old": [_Sibling("config.json", "c1"), _Sibling("model.bin", "w1", lfs=True)],
        "new": [_Sibling("config.json", "c1"), _Sibling("model.bin", "w2", lfs=True),
                _Sibling("README.md", "r2")],
    })
    _dry_run(monkeypatch, {"config.json": 2, "model.bin": 484_000_000})
    update = model_updates.check_revision(spec, api=hub)
    assert update is not None
    assert (update.local_sha, update.remote_sha) == ("old", "new")
    assert update.files == ("config.json", "model.bin"), "only what the model uses"
    assert update.size_bytes == 484_000_002
    assert update.key == "small@new"


def test_a_commit_that_only_touches_the_readme_is_not_an_update(tmp_path, monkeypatch):
    from windictoo import model_updates

    spec = _installed(tmp_path, monkeypatch, {"config.json": b"{}", "model.bin": b"w"})
    hub = _Hub("new", {
        "old": [_Sibling("config.json", "c1"), _Sibling("model.bin", "w1", lfs=True)],
        "new": [_Sibling("config.json", "c1"), _Sibling("model.bin", "w1", lfs=True),
                _Sibling("README.md", "r2")],
    })
    assert model_updates.check_revision(spec, api=hub) is None


def test_the_same_revision_costs_one_question(tmp_path, monkeypatch):
    from windictoo import model_updates

    spec = _installed(tmp_path, monkeypatch, {"model.bin": b"w"})
    hub = _Hub("old", {"old": [_Sibling("model.bin", "w1", lfs=True)]})
    assert model_updates.check_revision(spec, api=hub) is None
    assert hub.calls == [None]


def test_a_file_gone_upstream_is_not_offered(tmp_path, monkeypatch):
    """Fetching names that no longer exist would leave half a model."""
    from windictoo import model_updates

    spec = _installed(tmp_path, monkeypatch, {"config.json": b"{}", "model.bin": b"w"})
    hub = _Hub("new", {
        "old": [_Sibling("config.json", "c1"), _Sibling("model.bin", "w1", lfs=True)],
        "new": [_Sibling("config.json", "c2"), _Sibling("model.safetensors", "w2", lfs=True)],
    })
    assert model_updates.check_revision(spec, api=hub) is None


def test_pinned_and_missing_models_never_ask_about_revisions(monkeypatch):
    from windictoo import engine, model_updates

    assert model_updates.check_revision(engine.spec("gigaam-v4"), api=_NoNetwork()) is None
    monkeypatch.setattr(engine, "snapshot_dir", lambda m: None)
    assert model_updates.check_revision(engine.spec("small"), api=_NoNetwork()) is None


def test_no_network_means_no_offer_not_an_error(tmp_path, monkeypatch):
    from windictoo import model_updates

    spec = _installed(tmp_path, monkeypatch, {"model.bin": b"w"})

    class Offline:
        def model_info(self, *a, **k):
            raise ConnectionError("offline")

    assert model_updates.check_revision(spec, api=Offline()) is None
    assert model_updates.find_offer(spec, [], api=Offline()) is None


def test_a_dismissed_revision_comes_back_when_the_repository_moves_again(tmp_path, monkeypatch):
    from windictoo import model_updates

    spec = _installed(tmp_path, monkeypatch, {"model.bin": b"w"})
    hub = _Hub("new", {"old": [_Sibling("model.bin", "w1", lfs=True)],
                       "new": [_Sibling("model.bin", "w2", lfs=True)]})
    _dry_run(monkeypatch, {"model.bin": 10})
    assert model_updates.find_offer(spec, ["small@new"], api=hub) is None
    hub.revisions["newer"] = [_Sibling("model.bin", "w3", lfs=True)]
    hub.main_sha = "newer"
    offer = model_updates.find_offer(spec, ["small@new"], api=hub)
    assert offer is not None and offer.kind == "update" and offer.key == "small@newer"


def test_whisper_loads_what_is_on_disk_without_asking_the_hub(monkeypatch):
    """faster-whisper asks the Hub on every load and fetches a new revision
    unasked; the update now waits for the user to agree to it."""
    import faster_whisper
    from huggingface_hub.errors import LocalEntryNotFoundError

    from windictoo import engine

    calls = []

    class FakeWhisper:
        def __init__(self, *a, local_files_only=False, **k):
            calls.append(local_files_only)
            if local_files_only and missing:
                raise LocalEntryNotFoundError("not cached")

    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeWhisper)
    cfg = Config(model="small")

    missing = False
    engine.FasterWhisperEngine(cfg, engine.spec("small")).load()
    assert calls == [True], "a cached model loads without the network"

    calls.clear()
    missing = True
    engine.FasterWhisperEngine(cfg, engine.spec("small")).load()
    assert calls == [True, False], "a model not yet on disk is still fetched"


if __name__ == "__main__":
    # Этот файл — pytest-модуль без собственного раннера: прямой запуск
    # `python tests/test_pipeline.py` выполнял только импорты и выходил с 0,
    # то есть докладывал успех, не прогнав ни одной из 78 проверок. Докстринг
    # сверху обещает «skipped (never silently passed)» — вот то же обещание
    # для самого файла. Найдено 08.10.2026 при уборке репозитория.
    raise SystemExit(pytest.main([__file__, "-q"]))
