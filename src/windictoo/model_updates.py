"""Is there something newer than the recognition model on disk?

Two kinds of "newer", and they reach the user differently.

* **A new revision of the same repository** — the authors fixed or retrained
  something and pushed it under the same name. Nothing asked about this
  before: onnx-asr resolves cached files first and never looks again, and
  faster-whisper did look on every load but then fetched the new files unasked
  in the middle of starting up. Both now stay on what is on disk (see
  engine.FasterWhisperEngine.load), and this module finds out that a newer
  revision exists so the interface can offer it.
* **A newer model altogether** — GigaAM v4 after v3. That takes code (a new
  catalogue entry, sometimes a new backend), so it arrives with a WinDictoo
  release; ModelSpec.successor names it, and this module turns that into an
  offer to switch.

The request that started this, 28.11.2026: «уже вышла новая модель, но у нас
нет вообще возможности её обновить, у нас нет автоматической проверки
обновлений самих моделей».

Everything here is best-effort, like the app's own update check: no network,
a rate limit or an unexpected answer means "nothing to offer", never an error.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from . import engine

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RevisionUpdate:
    """The model's repository has moved on, and a file the model uses changed."""

    model: engine.ModelSpec
    local_sha: str
    remote_sha: str
    files: tuple[str, ...]  # repository paths to fetch: the ones in use now
    size_bytes: int  # what fetching them will actually download

    @property
    def key(self) -> str:
        """What "Later" remembers, so a dismissed update stays quiet until
        the repository moves again."""
        return f"{self.model.id}@{self.remote_sha}"


def successor_of(model: engine.ModelSpec) -> engine.ModelSpec | None:
    """The catalogue entry that replaces `model`, if any."""
    if model.successor is None:
        return None
    for candidate in engine.MODELS:
        if candidate.id == model.successor:
            return candidate
    log.warning("model %s names an unknown successor %r", model.id, model.successor)
    return None


def files_in_use(model: engine.ModelSpec) -> list[str]:
    """Repository paths of every file in the cached snapshot.

    Each backend fetches only what it needs (one quantisation out of four,
    the decoder graphs and not the encoder's other variants, ...), so the
    snapshot itself is the most exact list of what an update has to replace,
    and it keeps this module out of each backend's naming rules.
    """
    snapshot = engine.snapshot_dir(model)
    if snapshot is None:
        return []
    return sorted(p.relative_to(snapshot).as_posix() for p in snapshot.rglob("*") if p.is_file())


def _identity(sibling) -> str | None:
    """What says two revisions hold the same file: the LFS hash for weights,
    the git blob id for everything small."""
    lfs = getattr(sibling, "lfs", None)
    if lfs is not None:
        return getattr(lfs, "sha256", None)
    return getattr(sibling, "blob_id", None)


def check_revision(model: engine.ModelSpec, api=None) -> RevisionUpdate | None:
    """A newer revision of `model` that changes a file it uses, or None.

    None as well for a model that is not downloaded (nothing to update; the
    first load fetches the current revision anyway) and for a pinned one (its
    pin moves with a WinDictoo release, see ModelSpec.revision).
    """
    if model.revision is not None:
        return None
    snapshot = engine.snapshot_dir(model)
    if snapshot is None or not engine.is_on_disk(model):
        return None
    files = files_in_use(model)
    if not files:
        return None
    try:
        from huggingface_hub import HfApi, snapshot_download
        from huggingface_hub.errors import RevisionNotFoundError

        api = api or HfApi()
        remote = api.model_info(model.hf_repo, files_metadata=True)
        local_sha = snapshot.name
        if not remote.sha or remote.sha == local_sha:
            return None
        after = {s.rfilename: _identity(s) for s in (remote.siblings or [])}
        missing = [f for f in files if f not in after]
        if missing:
            # Renamed or removed upstream: fetching the old names would leave
            # an incomplete model behind. A backend that reads the new layout
            # comes with a WinDictoo release, not from here.
            log.info("%s: %s moved on but no longer has %s; not offering it",
                     model.id, model.hf_repo, ", ".join(missing))
            return None
        try:
            local = api.model_info(model.hf_repo, revision=local_sha, files_metadata=True)
            before = {s.rfilename: _identity(s) for s in (local.siblings or [])}
        except RevisionNotFoundError:
            before = {}  # history rewritten upstream: treat every file as new
        changed = [f for f in files if before.get(f) is None or before[f] != after[f]]
        if not changed:
            # A README or a variant we do not use; the model itself is the same.
            return None
        # Measured by the downloader itself rather than summed from the list:
        # without symlinks (Windows without developer mode) the cache keeps no
        # blobs, so even the unchanged files of a new revision come down again.
        plan = snapshot_download(model.hf_repo, cache_dir=engine.cache_root(model),
                                 allow_patterns=files, dry_run=True)
        size = sum(item.file_size for item in plan if item.will_download)
        log.info("%s: update %s -> %s changes %s (%d bytes to fetch)",
                 model.id, local_sha[:8], remote.sha[:8], ", ".join(changed), size)
        return RevisionUpdate(model, local_sha, remote.sha, tuple(files), size)
    except Exception as exc:  # noqa: BLE001 - an update check must never break anything
        log.info("model update check for %s failed: %s", model.id, exc)
        return None


@dataclass(frozen=True)
class Offer:
    """What the interface proposes for the model in use: switch to its
    successor, or update it to a new revision."""

    kind: str  # "switch" | "update"
    key: str  # what config.dismissed_model_offers remembers after "Later"
    current: engine.ModelSpec
    target: engine.ModelSpec  # the model in use once the offer is accepted
    size_bytes: int  # what accepting it downloads; 0 when already on disk
    update: RevisionUpdate | None = None


def find_offer(model: engine.ModelSpec, dismissed: list[str], *, force: bool = False,
               api=None) -> Offer | None:
    """The one thing worth proposing for `model`, if any.

    A successor wins over a revision update — there is little point in
    refreshing v3 for someone about to be offered v4 — and is decided from the
    catalogue alone, without the network. `force` is the manual "Check for
    updates" button: it brings back offers dismissed with "Later".
    """
    successor = successor_of(model)
    if successor is not None and (force or successor.id not in dismissed):
        size = 0 if engine.is_on_disk(successor) else successor.size_mb * 1_000_000
        return Offer("switch", successor.id, model, successor, size)
    update = check_revision(model, api)
    if update is not None and (force or update.key not in dismissed):
        return Offer("update", update.key, model, model, update.size_bytes, update)
    return None


def apply(update: RevisionUpdate) -> Path:
    """Download the new revision, then drop the old one from the cache.

    Raises on a failed download: the caller shows it, and the old revision is
    still on disk and still what loads. Only after the new one is complete is
    the old one removed — on Windows without symlinks each revision holds its
    own full copy, and a 3 GB Whisper left behind twice is real disk.
    """
    from huggingface_hub import scan_cache_dir, snapshot_download

    model = update.model
    # By branch, not by the commit the check saw: that moves "refs/main",
    # which is what both loaders resolve the model through, and if the
    # repository moved again since the check, the newest is what we want.
    path = Path(snapshot_download(model.hf_repo, cache_dir=engine.cache_root(model),
                                  allow_patterns=list(update.files)))
    if path.name != update.local_sha:
        # Without symlinks a snapshot file *is* its blob, so the cache manager
        # deletes it with the snapshot folder and then reports "Couldn't
        # delete blob: file not found" with a full traceback, for a removal
        # that worked (seen on 28.11.2026). Kept out of windictoo.log, where
        # it would read as a failed update.
        manager = logging.getLogger("huggingface_hub.utils._cache_manager")
        level = manager.level
        manager.setLevel(logging.ERROR)
        try:
            cache = scan_cache_dir(engine.cache_root(model))
            cache.delete_revisions(update.local_sha).execute()
        except Exception as exc:  # noqa: BLE001 - the update itself succeeded
            log.info("could not remove the old revision of %s: %s", model.id, exc)
        finally:
            manager.setLevel(level)
    log.info("%s updated to %s", model.id, path.name[:8])
    return path
