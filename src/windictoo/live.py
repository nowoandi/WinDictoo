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
is known for those stray full stops. So every piece is recognised together
with the last seconds of the one before, and what was heard across the cut
decides how the two are joined.
"""

from __future__ import annotations

import logging
import re
import threading

import numpy as np

from . import engine
from .audio import SAMPLE_RATE, _resample

log = logging.getLogger(__name__)

# The shortest piece worth cutting off. 6 to 30 s gave equally good texts, and
# the shorter the pieces, the less is left at the end. Whisper is the
# exception: it always works through a window of 30 s, however little is in
# it, so its pieces are made to fill one together with the overlap.
PIECE_SEC = 8.0
WHISPER_PIECE_SEC = 20.0
# How long the speaker has to be quiet for a cut. Andrey speaks for half a
# minute without a pause of 0.5 s (27.12.2026).
PAUSE_SEC = 0.3
# Speech is a frame this far above the quietest level heard lately.
SPEECH_DB = 12.0
# The remainder after the last cut is skipped only when it never even came
# near speech: a model given pure silence invents a word, but a softly spoken
# last word must not be lost.
SILENCE_DB = 6.0
# How much of the piece before a cut is heard again with the piece after it.
OVERLAP_SEC = 6.0
_FRAMES_PER_SEC = 50
_FLOOR_RISE_DB = 0.06  # per frame, 3 dB a second
_POLL_SEC = 0.25


class PauseFinder:
    """Finds places to cut in audio that is still arriving."""

    def __init__(self, rate: int, piece_sec: float) -> None:
        self._frame = rate // _FRAMES_PER_SEC
        self._piece = piece_sec * rate
        self._rest = np.zeros(0, dtype=np.float32)
        self.floor: float | None = None  # the room without speech, in dB
        self._pos = 0
        self._cut = 0
        self._quiet = 0
        self._heard = False
        self.longest_quiet = 0  # frames; tells from the log why nothing was cut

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
        if self._heard:
            self.longest_quiet = max(self.longest_quiet, self._quiet)
        if (not self._heard or self._pos - self._cut < self._piece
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


def splice(text: str, heard: str) -> str | None:
    """Continue `text` with `heard`, which starts a few seconds before `text`
    ends. The last two words of `text` have to be found in it, once: up to
    there `text` is kept, from the last word on `heard` is right about the
    punctuation. None if they are not."""
    words, more = _words(text), _words(heard)
    if len(words) < 2:
        return None
    last = [_bare(w) for w in words[-2:]]
    found = [i for i in range(1, len(more)) if [_bare(w) for w in more[i - 1:i + 1]] == last]
    if len(found) != 1:
        return None
    return " ".join(words[:-1] + more[found[0]:])


class LiveRecognition:
    """One dictation being recognised piece by piece as it is recorded.

    `blocks` is the recorder's own list for this recording, still being
    appended to by the audio callback; it is only ever read here.
    """

    def __init__(self, transcriber, blocks: list[np.ndarray], rate: int) -> None:
        self.transcriber = transcriber
        self._blocks = blocks
        self._rate = rate
        whisper = transcriber.spec.engine == engine.WHISPER
        self._finder = PauseFinder(rate, WHISPER_PIECE_SEC if whisper else PIECE_SEC)
        self._taken = 0
        self._pending = np.zeros(0, dtype=np.float32)  # audio since the last cut
        self._before = self._pending  # the last seconds before it
        self._cut = 0
        self._text = ""  # of everything before the cut
        self._pieces = 0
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
        cut = self._finder.push(audio)
        if cut is not None:
            piece = self._pending[:cut - self._cut]
            self._pending = self._pending[piece.size:]
            self._text = self._continued(self._before, piece, self._rate)
            self._before = piece[-int(OVERLAP_SEC * self._rate):]
            self._cut = cut
            self._pieces += 1

    def _continued(self, before: np.ndarray, piece: np.ndarray, rate: int) -> str:
        """The text so far, continued by that of `piece`."""
        if self._text:
            heard = self._recognise(np.concatenate([before, piece]), rate)
            joined = splice(self._text, heard)
            if joined is not None:
                return joined
            log.info("the words before a cut were not heard again; joining as it is")
        return f"{self._text} {self._recognise(piece, rate)}".strip()

    def _recognise(self, audio: np.ndarray, rate: int) -> str:
        # The language found in the first piece holds for the rest.
        text, language = self.transcriber.transcribe(
            _resample(audio, rate, SAMPLE_RATE), self._language)
        self._language = self._language or language
        return text

    def cancel(self) -> None:
        self._over.set()

    def finish(self, audio: np.ndarray) -> tuple[str, str | None]:
        """`audio` is the complete recording at 16 kHz; returns its text."""
        self._over.set()
        self._thread.join()
        if self._failed or not self._pieces:
            if audio.size > PIECE_SEC * SAMPLE_RATE:
                log.info("nothing was recognised while recording; the longest pause was %.2fs",
                         self._finder.longest_quiet / _FRAMES_PER_SEC)
            return self.transcriber.transcribe(audio)
        cut = round(self._cut * SAMPLE_RATE / self._rate)
        before = audio[max(0, cut - int(OVERLAP_SEC * SAMPLE_RATE)):cut]
        rest = audio[cut:]
        levels = _levels(rest, SAMPLE_RATE // _FRAMES_PER_SEC)
        if levels.size and levels.max() - self._finder.floor > SILENCE_DB:
            self._text = self._continued(before, rest, SAMPLE_RATE)
        log.info("%d piece(s) were recognised while recording, %.1fs were left",
                 self._pieces, rest.size / SAMPLE_RATE)
        return self._text, self._language
