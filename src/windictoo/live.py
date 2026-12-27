"""Recognise the finished part of a long dictation while the key is still down.

Recognition used to begin only when the key came up, so the wait grew with the
dictation: 0.9 s after half a minute of speech, 2.2 s (often 4-5 s) after a
minute or more, measured over 2700 real dictations. Hex, which Andrey tried on
27.12.2026 («Я вижу, что диктовка срабатывает быстрее, чем у нас»), has
nothing left to do by then but the last stretch, because everything before the
last pause was recognised during the dictation. The idea is Hex's
(github.com/anomalyco/hex, MIT); the code here is our own.

Two things follow from cutting only at pauses and only after PIECE_SEC:
- a dictation shorter than that is recognised in one pass, exactly as before;
- no pass gets long, and memory grows with the longest pass (see engine.py).

The price is that the model hears each piece without its neighbours and may
end a sentence where the speaker only stopped to think ("посмотри. Какие" for
"посмотри, какие"): at one cut in seven, on texts read with such pauses. Hex
is known for those stray full stops. So the few seconds around every cut are
recognised once more in one go, and the punctuation there is taken from that.
"""

from __future__ import annotations

import logging
import re
import threading

import numpy as np

from .audio import SAMPLE_RATE, _resample

log = logging.getLogger(__name__)

# The shortest piece worth cutting off, and how long the speaker has to be
# quiet for the cut. From 8 to 30 s the result was equally good; 15 s leaves
# about 0.3 s to wait for, which is what a dictation that long takes anyway.
PIECE_SEC = 15.0
PAUSE_SEC = 0.5
# Speech is a frame this far above the quietest level heard lately.
SPEECH_DB = 12.0
# The remainder after the last cut is skipped only when it never even came
# near speech: a model given pure silence invents a word, but a softly spoken
# last word must not be lost.
SILENCE_DB = 6.0
# How much is heard again on either side of a cut.
JOIN_SEC = 6.0
_FRAMES_PER_SEC = 50
_FLOOR_RISE_DB = 0.06  # per frame, 3 dB a second
_POLL_SEC = 0.25


class PauseFinder:
    """Finds places to cut in audio that is still arriving."""

    def __init__(self, rate: int) -> None:
        self._frame = rate // _FRAMES_PER_SEC
        self._rest = np.zeros(0, dtype=np.float32)
        self.floor: float | None = None  # the room without speech, in dB
        self._pos = 0
        self._cut = 0
        self._quiet = 0
        self._heard = False

    def push(self, audio: np.ndarray) -> int | None:
        """Take the next stretch of audio; return where to cut, if anywhere,
        as a sample position counted from the very beginning."""
        audio = np.concatenate([self._rest, audio])
        n = audio.size // self._frame
        self._rest = audio[n * self._frame:]
        if not n:
            return None
        cut = None
        for level in _levels(audio, self._frame).tolist():
            cut = self._step(level) or cut
        return cut

    def _step(self, level: float) -> int | None:
        self._pos += self._frame
        if self.floor is None or level < self.floor:
            self.floor = level
        else:
            self.floor += _FLOOR_RISE_DB
        if level - self.floor > SPEECH_DB:
            self._heard = True
            self._quiet = 0
            return None
        self._quiet += 1
        rate = self._frame * _FRAMES_PER_SEC
        if (not self._heard or self._pos - self._cut < PIECE_SEC * rate
                or self._quiet < PAUSE_SEC * _FRAMES_PER_SEC):
            return None
        # The middle of the quiet so far, so both sides keep some silence.
        self._cut = self._pos - self._quiet * self._frame // 2
        self._quiet = 0
        self._heard = False
        return self._cut


def _levels(audio: np.ndarray, frame: int) -> np.ndarray:
    """Loudness of each whole frame in dB. The mean is removed because some
    microphones carry a constant offset louder than the speech on top of it."""
    frames = audio[: audio.size // frame * frame].reshape(-1, frame)
    power = np.square(frames - frames.mean(axis=1, keepdims=True)).mean(axis=1)
    return 10.0 * np.log10(np.maximum(power, 1e-10))


def _words(text: str) -> list[str]:
    """The words of `text` with their punctuation; a dash standing alone
    belongs to the word before it."""
    words: list[str] = []
    for word in text.split():
        if words and not _bare(word):
            words[-1] += " " + word
        else:
            words.append(word)
    return words


def _bare(word: str) -> str:
    return re.sub(r"\W", "", word).lower()


def mend(before: str, after: str, across: str) -> tuple[str, str]:
    """Correct how `before` ends and `after` begins by `across`, the text of
    the seconds around the cut between them. Only the punctuation and the
    capital letter can change, and only if both words are found there."""
    left, right, heard = _words(before), _words(after), _words(across)
    if not left or not right:
        return before, after
    here = _bare(left[-1]), _bare(right[0])
    found = [i for i in range(len(heard) - 1)
             if (_bare(heard[i]), _bare(heard[i + 1])) == here]
    if len(found) != 1:
        return before, after
    left[-1], right[0] = heard[found[0]], heard[found[0] + 1]
    return " ".join(left), " ".join(right)


class LiveRecognition:
    """One dictation being recognised piece by piece as it is recorded.

    `blocks` is the recorder's own list for this recording, still being
    appended to by the audio callback; it is only ever read here.
    """

    def __init__(self, transcriber, blocks: list[np.ndarray], rate: int) -> None:
        self.transcriber = transcriber
        self._blocks = blocks
        self._rate = rate
        self._finder = PauseFinder(rate)
        self._taken = 0
        self._pending = np.zeros(0, dtype=np.float32)  # audio since the last cut
        self._before = self._pending  # the last seconds before it
        self._cut = 0
        self._texts: list[str] = []
        self._across: list[str] = []  # the text around each cut, see mend()
        self._language: str | None = None
        self._failed = False
        self._over = threading.Event()
        self._thread = threading.Thread(target=self._run, name="live-recognition", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            while not self._over.wait(_POLL_SEC):
                self._advance()
        except Exception:  # noqa: BLE001 - the whole recording is still there
            log.exception("recognising while recording failed; the whole dictation follows")
            self._failed = True

    def _advance(self) -> None:
        fresh = self._blocks[self._taken:]
        if not fresh:
            return
        self._taken += len(fresh)
        audio = np.concatenate(fresh)
        self._pending = np.concatenate([self._pending, audio])
        join = int(JOIN_SEC * self._rate)
        if len(self._across) < len(self._texts) and self._pending.size >= join:
            self._across.append(self._recognise(
                np.concatenate([self._before, self._pending[:join]])))
        cut = self._finder.push(audio)
        if cut is not None:
            piece = self._pending[:cut - self._cut]
            self._pending, self._before = self._pending[piece.size:], piece[-join:]
            self._texts.append(self._recognise(piece))
            self._cut = cut

    def _recognise(self, audio: np.ndarray, rate: int | None = None) -> str:
        text, language = self.transcriber.transcribe(
            _resample(audio, rate or self._rate, SAMPLE_RATE))
        self._language = self._language or language
        return text

    def cancel(self) -> None:
        self._over.set()

    def finish(self, audio: np.ndarray) -> tuple[str, str | None]:
        """`audio` is the complete recording at 16 kHz; returns its text."""
        self._over.set()
        self._thread.join()
        if self._failed or not self._texts:
            return self.transcriber.transcribe(audio)
        cut = round(self._cut * SAMPLE_RATE / self._rate)
        rest = audio[cut:]
        texts, across = list(self._texts), list(self._across)
        levels = _levels(rest, SAMPLE_RATE // _FRAMES_PER_SEC)
        if levels.size and levels.max() - self._finder.floor > SILENCE_DB:
            texts.append(self._recognise(rest, SAMPLE_RATE))
            if len(across) < len(self._texts):
                join = int(JOIN_SEC * SAMPLE_RATE)
                across.append(self._recognise(audio[max(0, cut - join):cut + join], SAMPLE_RATE))
        for i, heard in enumerate(across[:len(texts) - 1]):
            texts[i], texts[i + 1] = mend(texts[i], texts[i + 1], heard)
        log.info("%d piece(s) were recognised while recording, %.1fs were left",
                 len(self._texts), rest.size / SAMPLE_RATE)
        return " ".join(t for t in texts if t), self._language
