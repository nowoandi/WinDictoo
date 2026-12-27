"""Speech-to-text backends and the catalogue of models the app offers.

Two backends sit behind one interface:

* **faster-whisper** (CTranslate2) — the original engine. 99 languages, and
  the only one that lets the user *pick* the spoken language.
* **onnx-asr** (onnxruntime) — GigaAM v3 for Russian, GigaAM Multilingual v2
  for 21 languages and Parakeet TDT v3 for 25 European ones. All are markedly
  faster on CPU than Whisper at
  comparable or better accuracy, and all already emit punctuation and
  capitalisation, which is what makes them usable for dictation at all
  (the plain `gigaam-v3-rnnt` variant returns bare lowercase words — the
  `e2e` variants are the ones with punctuation, hence the ids below).

onnxruntime is already a faster-whisper dependency — it runs Silero VAD —
so the second backend costs the packaged build essentially nothing.

A third, **plain CTC over onnxruntime**, runs GigaAM v4 (27.11.2026): onnx-asr
could not load it when it came out, and the official weights are PyTorch only.
onnx-asr 0.13 can, from an export of its own; that would be a second download
of the same model. The ONNX export used here is a third party's, so it is pinned to
the revision whose files were checked (see ModelSpec.revision) — what runs on
a user's machine changes only when a WinDictoo release moves the pin.

None of the onnx models takes a language argument: GigaAM v3 is Russian-only,
GigaAM v4 handles Russian and English, and Parakeet and GigaAM Multilingual
detect the language themselves. `ModelSpec.honors_language` records that, so the interface can grey
out the picker instead of silently ignoring what the user chose.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

from .config import MODELS_DIR, ONNX_MODELS_DIR, Config

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000

WHISPER = "whisper"
ONNX = "onnx"
CTC = "onnx-ctc"

# The 25 European languages Parakeet TDT 0.6B v3 was trained on. Only the
# overlap with the app's own picker (windictoo.gui.LANGS) is ever shown, but
# the full set is what decides whether a language is supported at all.
_PARAKEET_LANGS = (
    "bg", "hr", "cs", "da", "nl", "en", "et", "fi", "fr", "de", "el", "hu",
    "it", "lv", "lt", "mt", "pl", "pt", "ro", "ru", "sk", "sl", "es", "sv", "uk",
)


# What GigaAM Multilingual v2 was trained on, by its model card.
_GIGAAM_MULTI_LANGS = (
    "ru", "en", "kk", "ky", "uz", "be", "fr", "es", "ba", "ka", "hy", "ro",
    "tk", "az", "tg", "de", "it", "nl", "pl", "pt", "tt",
)


@dataclass(frozen=True)
class ModelSpec:
    """One entry in the model picker.

    `id` is what lands in config.json; `backend` is what the backend itself
    calls the model. They differ for the onnx entries so the config stays
    readable ("gigaam-v3-ru") and stable if we ever switch variant.

    `hf_repo` is only used to find the files on disk and measure download
    progress — both backends fetch through huggingface_hub, which lays a
    repository out as "models--<owner>--<name>" under its cache root.
    """

    id: str
    engine: str
    backend: str
    title: str
    size_mb: int
    hf_repo: str
    # Languages the model can transcribe; None means "every Whisper language".
    langs: tuple[str, ...] | None
    # False when the model ignores Config.language (picks or fixes it itself).
    honors_language: bool
    quantization: str | None = None
    # A commit of hf_repo to stay on. Set for repositories outside the model
    # authors' and the backend's own hands, where a silent push would
    # otherwise reach every user; None follows the repository's main branch,
    # and model_updates offers its new revisions.
    revision: str | None = None
    # The files to fetch, for backends that do not pick their own (CTC).
    files: tuple[str, ...] = ()
    # Id of the catalogue entry that replaces this one. model_updates turns it
    # into an offer to switch, so a user on GigaAM v3 learns that v4 exists
    # without reading release notes.
    successor: str | None = None

    def supports(self, lang: str) -> bool:
        """`lang` is a Whisper-style code, or "auto"."""
        if self.langs is None:
            return True
        if lang == "auto":
            # Only meaningful for a model that detects on its own; a
            # single-language model is trivially "auto" too.
            return True
        return lang in self.langs

    @property
    def fixed_language(self) -> str | None:
        """The one language this model always transcribes, if it has one."""
        if self.langs is not None and len(self.langs) == 1:
            return self.langs[0]
        return None


MODELS: tuple[ModelSpec, ...] = (
    ModelSpec("tiny", WHISPER, "tiny", "Whisper tiny", 75,
              "Systran/faster-whisper-tiny", None, True),
    ModelSpec("base", WHISPER, "base", "Whisper base", 145,
              "Systran/faster-whisper-base", None, True),
    ModelSpec("small", WHISPER, "small", "Whisper small", 485,
              "Systran/faster-whisper-small", None, True),
    ModelSpec("medium", WHISPER, "medium", "Whisper medium", 1500,
              "Systran/faster-whisper-medium", None, True),
    ModelSpec("large-v3", WHISPER, "large-v3", "Whisper large-v3", 3000,
              "Systran/faster-whisper-large-v3", None, True),
    # 27.12.2026: as accurate as large-v3 is expected to be on our Russian and
    # German clips (0 of 104 and 1 of 91 words wrong), at half the size. Still
    # 5 s for a short phrase on a fast processor, so it is there for the
    # languages nothing faster covers, Turkish and Chinese among them.
    ModelSpec("large-v3-turbo", WHISPER, "large-v3-turbo", "Whisper large-v3-turbo", 1620,
              "mobiuslabsgmbh/faster-whisper-large-v3-turbo", None, True),
    # Checked on 28.11.2026 against GigaAM v3 on the same synthesized clips
    # (Russian with numbers, a 52-second passage, English): never worse, and
    # English went from "Latest Bild Report Befor the Meading" to correct. The
    # pin is the revision those files came from; their SHA-256 matched the
    # repository's own SHA256SUMS.
    ModelSpec(
        "gigaam-v4", CTC, "ctc-e2e", "GigaAM v4", 243,
        "ai-babai/gigaam-v4-onnx", ("ru", "en"), False, quantization="int8",
        revision="b383b237364db47ff2e0682cde51be5396c97b7b",
        files=("ctc-e2e/preprocessor.onnx", "ctc-e2e/model.int8.onnx",
               "ctc-e2e/tokens.txt"),
    ),
    # Russian, German and English from one model without switching. Checked on
    # 27.12.2026 on synthesized clips: 0 of 104 Russian, 1 of 91 German and 1
    # of 67 English words wrong, 0.2 s for a 5-second phrase on four threads.
    # Within one dictation it stays with the language it began in.
    ModelSpec(
        "gigaam-multi-v2", ONNX, "gigaam-multilingual-v2-e2e-rnnt", "GigaAM Multilingual v2", 805,
        "istupakov/gigaam-multilingual-v2-onnx", _GIGAAM_MULTI_LANGS, False, quantization="int8",
        revision="39b9977f675ece233cb98c6a6aad03262bc47165",
    ),
    ModelSpec(
        "gigaam-v3-ru", ONNX, "gigaam-v3-e2e-rnnt", "GigaAM v3", 216,
        "istupakov/gigaam-v3-onnx", ("ru",), False, quantization="int8",
        successor="gigaam-v4",
    ),
    ModelSpec(
        "parakeet-v3", ONNX, "nemo-parakeet-tdt-0.6b-v3", "Parakeet v3", 639,
        "istupakov/parakeet-tdt-0.6b-v3-onnx", _PARAKEET_LANGS, False,
        quantization="int8",
    ),
)

_BY_ID = {m.id: m for m in MODELS}

DEFAULT_MODEL = "small"


def spec(model_id: str) -> ModelSpec:
    """The catalogue entry for `model_id`, falling back to the default.

    A config written by a newer build (or hand-edited, which the README
    invites) must not brick dictation, so an unknown id degrades to Whisper
    small rather than raising.
    """
    found = _BY_ID.get(model_id)
    if found is None:
        log.warning("unknown model %r, falling back to %s", model_id, DEFAULT_MODEL)
        return _BY_ID[DEFAULT_MODEL]
    return found


def models_for(lang: str) -> tuple[ModelSpec, ...]:
    """Catalogue entries able to handle `lang`."""
    return tuple(m for m in MODELS if m.supports(lang))


# ------------------------------------------------------------ download progress


def cache_root(model: ModelSpec) -> Path:
    """The huggingface_hub cache this model's backend downloads into."""
    return MODELS_DIR if model.engine == WHISPER else ONNX_MODELS_DIR


def model_dir(model: ModelSpec) -> Path:
    """Where huggingface_hub puts this model's files."""
    return cache_root(model) / ("models--" + model.hf_repo.replace("/", "--"))


def bytes_on_disk(model: ModelSpec) -> int:
    """How much of the model is already downloaded.

    Measuring the directory beats hooking huggingface_hub's progress bars:
    it is the same for both backends, survives their internals changing, and
    counts the partial ".incomplete" files a download is still writing. It is
    an estimate — ModelSpec.size_mb is the published size of the variant we
    ask for, and a directory can also hold files from an earlier download of
    a different quantisation — so callers should clamp it.
    """
    directory = model_dir(model)
    if not directory.exists():
        return 0
    total = 0
    try:
        for path in directory.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:  # vanished mid-walk; it is only an estimate
                    pass
    except OSError:
        return total
    return total


def download_fraction(model: ModelSpec) -> float:
    """0.0-1.0 of the expected download, clamped."""
    expected = max(1, model.size_mb) * 1_000_000
    return min(1.0, bytes_on_disk(model) / expected)


# A snapshot whose largest file falls short of this share of the published size
# carries a config and a vocabulary but no weights: a partial materialisation.
_WEIGHT_SHARE = 0.5


def snapshot_dir(model: ModelSpec) -> Path | None:
    """The cached revision huggingface_hub would resolve this model to."""
    directory = model_dir(model)
    if model.revision is not None:
        # Fetched by commit, so huggingface_hub wrote no "refs/main" at all.
        sha = model.revision
    else:
        try:
            sha = (directory / "refs" / "main").read_text(encoding="utf-8").strip()
        except OSError:
            return None
    snapshot = directory / "snapshots" / sha
    return snapshot if snapshot.is_dir() else None


def is_on_disk(model: ModelSpec) -> bool:
    """True when the cache really holds this model, weights and all.

    A download that crashed or was interrupted leaves "refs" and "trees"
    behind and no snapshot at all. The model folder then exists, bytes_on_disk
    reports a few kilobytes, and huggingface_hub still knows the revision — so
    a model that had never been fetched looked installed, and picking it failed
    with whatever broke deepest inside the loader instead of with "it is not
    downloaded". Judged here from the files rather than by asking the backend,
    which is the very code that reports this badly.
    """
    snapshot = snapshot_dir(model)
    if snapshot is None:
        return False
    biggest = 0
    for path in snapshot.rglob("*"):
        if path.is_file():
            try:
                biggest = max(biggest, path.stat().st_size)
            except OSError:  # vanished mid-walk
                pass
    return biggest >= _WEIGHT_SHARE * max(1, model.size_mb) * 1_000_000


# --------------------------------------------------------------------- engines


class Engine(Protocol):
    """What Transcriber needs from a backend."""

    def load(self) -> None:
        """Fetch and initialise the model. Slow; safe to call repeatedly."""

    def transcribe(self, audio: np.ndarray,
                   language: str | None = None) -> tuple[str, str | None]:
        """Return (raw text, detected language or None) for 16 kHz mono float32.
        `language` spares a model that would have to detect it."""


class FasterWhisperEngine:
    def __init__(self, cfg: Config, model: ModelSpec) -> None:
        self.cfg = cfg
        self.model = model
        self._impl = None

    def load(self) -> None:
        if self._impl is not None:
            return
        from faster_whisper import WhisperModel

        from huggingface_hub.errors import LocalEntryNotFoundError

        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        log.info(
            "loading %s (%s, %d threads)",
            self.model.backend, self.cfg.compute_type, self.cfg.threads,
        )

        def build(local_only: bool):
            return WhisperModel(
                self.model.backend,
                device="cpu",
                compute_type=self.cfg.compute_type,
                cpu_threads=self.cfg.threads,
                download_root=str(MODELS_DIR),
                local_files_only=local_only,
            )

        # What is on disk first, the network only for a model that is not.
        # faster-whisper asks the Hub on every load by default, so each start
        # cost a round trip, and a new revision upstream would have been
        # downloaded unasked — gigabytes for large-v3 — in the middle of
        # starting up. New revisions are offered by model_updates instead.
        try:
            self._impl = build(local_only=True)
        except LocalEntryNotFoundError:
            self._impl = build(local_only=False)
        log.info("model loaded")

    def transcribe(self, audio: np.ndarray,
                   language: str | None = None) -> tuple[str, str | None]:
        self.load()
        if self.cfg.language != "auto":
            language = self.cfg.language
        segments, info = self._impl.transcribe(
            audio,
            language=language,
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=False,
        )
        return "".join(s.text for s in segments), getattr(info, "language", None)


def _session_options(threads: int):
    """Settings shared by both onnxruntime backends."""
    import onnxruntime

    # Honour the same thread slider Whisper uses; onnxruntime otherwise helps
    # itself to every core, which makes dictation fight the foreground app for
    # CPU on a laptop.
    opts = onnxruntime.SessionOptions()
    opts.intra_op_num_threads = threads
    # The plan it caches for every input length it has seen is never reused,
    # no two dictations being equally long, and never freed.
    opts.enable_mem_pattern = False
    return opts


class OnnxAsrEngine:
    def __init__(self, cfg: Config, model: ModelSpec) -> None:
        self.cfg = cfg
        self.model = model
        self._impl = None

    def load(self) -> None:
        if self._impl is not None:
            return
        import onnx_asr

        ONNX_MODELS_DIR.mkdir(parents=True, exist_ok=True)
        opts = _session_options(self.cfg.threads)
        log.info(
            "loading %s (%s, %d threads)",
            self.model.backend, self.model.quantization or "float32", self.cfg.threads,
        )
        self._impl = onnx_asr.load_model(
            self.model.backend,
            quantization=self.model.quantization,
            revision=self.model.revision,
            sess_options=opts,
        )
        log.info("model loaded")

    def transcribe(self, audio: np.ndarray,
                   language: str | None = None) -> tuple[str, str | None]:
        self.load()
        # No language argument: GigaAM Multilingual takes one, but heard the
        # same words whatever it was told; the others have no use for it.
        text = self._impl.recognize(audio, sample_rate=SAMPLE_RATE)
        return text, self.model.fixed_language


def fetch(model: ModelSpec, files: list[str], *, local_only: bool) -> Path:
    """Snapshot `files` of this model's repository, at its pinned revision if
    it has one; returns the snapshot folder."""
    from huggingface_hub import snapshot_download

    return Path(snapshot_download(
        model.hf_repo, revision=model.revision, cache_dir=cache_root(model),
        allow_patterns=files, local_files_only=local_only,
    ))


# One pass handled 3.5 minutes of speech without losing a word (11.8 s on four
# threads), but attention grows faster than the audio does. Past this the
# recording is cut at its quietest stretch, which in dictation is a pause.
_CTC_MAX_SAMPLES = 120 * SAMPLE_RATE
_CTC_MIN_SAMPLES = 60 * SAMPLE_RATE
_CTC_PAUSE_WINDOW = SAMPLE_RATE // 2


def split_long(audio: np.ndarray) -> list[np.ndarray]:
    """Cut `audio` into pieces no longer than _CTC_MAX_SAMPLES, each cut in
    the quietest half second between one and two minutes into the rest."""
    pieces = []
    while audio.size > _CTC_MAX_SAMPLES:
        span = audio[_CTC_MIN_SAMPLES:_CTC_MAX_SAMPLES]
        n = span.size // _CTC_PAUSE_WINDOW
        energy = np.square(span[: n * _CTC_PAUSE_WINDOW]).reshape(n, -1).mean(axis=1)
        cut = _CTC_MIN_SAMPLES + int(np.argmin(energy)) * _CTC_PAUSE_WINDOW + _CTC_PAUSE_WINDOW // 2
        pieces.append(audio[:cut])
        audio = audio[cut:]
    pieces.append(audio)
    return pieces


def ctc_greedy(log_probs: np.ndarray, length: int, blank: int, tokens: dict[int, str]) -> str:
    """Best label per frame, repeats collapsed, then blanks dropped — in that
    order, or a doubled letter separated by a blank ("сс") would merge."""
    labels = log_probs[:length].argmax(axis=-1)
    out = []
    previous = None
    for label in labels.tolist():
        if label != previous and label != blank:
            out.append(tokens.get(label, ""))
        previous = label
    return "".join(out)


class OnnxCtcEngine:
    """A CTC package of three files: a feature extractor graph, the acoustic
    model graph, and the token table. The contract is the export's own
    (ctc-e2e/USAGE.md): waveforms in, 64-bin log-mel features out; features
    in, per-frame log-probabilities out; U+2581 is a space."""

    def __init__(self, cfg: Config, model: ModelSpec) -> None:
        self.cfg = cfg
        self.model = model
        self._frontend = None
        self._asr = None
        self._run_options = None
        self._blank = 0
        self._tokens: dict[int, str] = {}

    def load(self) -> None:
        if self._asr is not None:
            return
        import onnxruntime
        from huggingface_hub.errors import LocalEntryNotFoundError

        ONNX_MODELS_DIR.mkdir(parents=True, exist_ok=True)
        files = list(self.model.files)
        try:
            root = fetch(self.model, files, local_only=True)
        except LocalEntryNotFoundError:
            root = fetch(self.model, files, local_only=False)
        package = root / self.model.backend
        opts = _session_options(self.cfg.threads)
        log.info(
            "loading %s/%s (%s, %d threads)",
            self.model.hf_repo, self.model.backend, self.model.quantization, self.cfg.threads,
        )
        providers = ["CPUExecutionProvider"]
        graph = next(Path(f).name for f in files if Path(f).name.startswith("model."))
        frontend = onnxruntime.InferenceSession(str(package / "preprocessor.onnx"), opts,
                                                providers=providers)
        asr = onnxruntime.InferenceSession(str(package / graph), opts, providers=providers)
        tokens = {}
        for line in (package / "tokens.txt").read_text(encoding="utf-8").splitlines():
            if line.strip():
                token, index = line.rsplit(" ", 1)
                tokens[int(index)] = token.replace("▁", " ")
        self._blank = int(asr.get_modelmeta().custom_metadata_map["blank_id"])
        self._tokens = tokens
        # onnxruntime keeps whatever the longest pass so far needed: one
        # dictation of 97 seconds left 2.2 GB behind until the program was
        # closed (24.12.2026). This hands it back after every pass, for about
        # 3 % of its time.
        self._run_options = onnxruntime.RunOptions()
        self._run_options.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu:0")
        self._frontend = frontend
        self._asr = asr
        log.info("model loaded")

    def _recognize(self, audio: np.ndarray) -> str:
        features, lengths = self._frontend.run(None, {
            "waveforms": audio[None, :].astype(np.float32, copy=False),
            "waveform_lengths": np.array([audio.size], dtype=np.int64),
        }, self._run_options)
        log_probs, encoded = self._asr.run(
            None, {"features": features, "feature_lengths": lengths}, self._run_options)
        return ctc_greedy(log_probs[0], int(encoded[0]), self._blank, self._tokens).strip()

    def transcribe(self, audio: np.ndarray,
                   language: str | None = None) -> tuple[str, str | None]:
        self.load()
        # The export rejects nothing shorter, but 20 ms is its stated floor and
        # a stray tap of the hotkey records less than that.
        if audio.size < SAMPLE_RATE // 50:
            return "", self.model.fixed_language
        text = " ".join(t for t in (self._recognize(p) for p in split_long(audio)) if t)
        return text, self.model.fixed_language


def make(cfg: Config, model: ModelSpec) -> Engine:
    if model.engine == CTC:
        return OnnxCtcEngine(cfg, model)
    if model.engine == ONNX:
        return OnnxAsrEngine(cfg, model)
    return FasterWhisperEngine(cfg, model)
