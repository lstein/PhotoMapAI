"""
embeddings.py

Implement image indexing and searching using a pluggable image/text encoder.
The encoder is selected via an ``encoder_spec`` string and built through
:func:`photomap.backend.encoders.build_encoder`. Defaults preserve the legacy
OpenAI CLIP ``ViT-B/32`` behavior.
"""

import asyncio
import gc
import logging
import os
import threading
import warnings
from collections import OrderedDict, deque
from collections.abc import Callable, Generator
from collections.abc import Set as AbstractSet
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

import networkx as nx
import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image, ImageOps
from pydantic import BaseModel
from sklearn.cluster import MiniBatchKMeans
from sklearn.neighbors import NearestNeighbors
from tqdm import tqdm
from umap import UMAP

from .encoders import (
    LEGACY_ENCODER_SPEC,
    EmbeddingCacheMismatch,
    ImageTextEncoder,
    build_encoder,
    capture_download_progress,
    default_min_search_score,
    get_cached_encoder,
)
from .media_types import IMAGE_EXTENSIONS, INDEXABLE_EXTENSIONS, is_video
from .metadata_extraction import MetadataExtractor
from .metadata_formatting import format_metadata
from .metadata_modules import SlideSummary
from .progress import IndexingCancelled, progress_tracker
from .thumbnail_cache import keep_hashes_for, thumbnail_dir
from .thumbnail_cache import prune as prune_thumbnails
from .util import atomic_savez
from .video import (
    VIDEO_METADATA_KEY,
    extract_video_frame,
    ffmpeg_known_unavailable,
)
from .video_cache import VideoFrameCache
from .video_transcode import TranscodeCache

logger = logging.getLogger(__name__)

# Production indexing pipeline defaults. Tuned via benchmark_encoders.py:
# batch_size=8 saturates GPU on all three bundled encoders, num_workers=4
# keeps it fed without hitting the GIL-contention regression seen at 8.
DEFAULT_BATCH_SIZE = 8
DEFAULT_NUM_WORKERS = 4

# Files larger than this pass the pixel-dimension gate on byte size alone,
# skipping the per-file header open (see _passes_dimension_gate). Tuned for
# the default 256px minimum: real photos over 500 KB are essentially never
# that small in pixels. (Validated by sampling a 122k-file real library,
# 2026-07-04: 0 of 1,175 sampled files over 500 KB failed the pixel gate.)
DIMENSION_PROBE_MAX_BYTES = 500 * 1024

# Default for the per-album ``min_image_bytes`` setting: files smaller than
# this are REJECTED by the gate on byte size alone, again skipping the header
# open. From the same 2026-07-04 sampling (5,000 files probed): at 8 KB the
# false-negative rate — real >=256px photos wrongly rejected — measured 0.15%
# (they exist: old heavily-compressed JPEGs go down to 6.5 KB), while 75% of
# the sub-256px thumbnail population falls below it. Raising this buys almost
# nothing and loses photos fast (16 KB -> 3.4% FN, 100 KB -> ~49%, which is
# the bug PR #269 fixed). The default is calibrated to the default 256px
# pixel gate; albums with a smaller pixel gate should lower it (both are
# editable side by side in the album editor).
DIMENSION_REJECT_MIN_BYTES = 8 * 1024

# The directory, next to an album's first image folder, that holds its index
# and everything derived from it (UMAP cache, thumbnails, scan bookkeeping).
DEFAULT_INDEX_DIRNAME = "photomap_index"

# Directory names (matched case-insensitively) that hold derived previews,
# never originals — pruned from the scan alongside our own photomap_index.
# NAS and desktop indexers can stash as many thumbnails as there are photos,
# and every one of them would be probed and rejected on each scan otherwise.
# Hidden (dot-prefixed) directories are pruned wholesale in the walk itself:
# on a photo library they are app caches (.shotwell/thumbs, .thumbnails,
# .dtrash, ...), and some hold thumbnails big enough to pass BOTH gates —
# Shotwell's 360px thumbs would otherwise be indexed as photos.
EXCLUDED_SCAN_DIRS = {
    DEFAULT_INDEX_DIRNAME,
    "@eadir",  # Synology
    "__macosx",  # AppleDouble cruft from unzipped archives
}

# Marker file next to embeddings.npz whose mtime records when an index
# create/update operation last COMPLETED — as opposed to the .npz mtime,
# which records when the index content last changed. A no-change update
# deliberately skips rewriting the .npz (and touching the .npz instead would
# spuriously invalidate the umap.npz staleness check), but the UI's "Index
# updated <when>" line should still show that the album was just refreshed.
LAST_UPDATED_FILENAME = "last_updated"

# Sidecar next to embeddings.npz remembering files the dimension gate
# rejected, keyed the same way as the index diff, with the size/mtime seen
# at rejection time. Lets update scans skip re-probing (re-opening) files
# that were already checked and turned away — on a library with a large
# thumbnail population that is as many header opens as the album has photos,
# on every single update.
SCAN_REJECTS_FILENAME = "scan_rejects.npz"

# One lock per umap.npz path, so two threads cannot both decide the cache is
# stale and both refit. Keyed by resolved path rather than by Embeddings
# instance: every request builds its own instance for the same album, so an
# instance-level lock would guard nothing.
_UMAP_BUILD_LOCKS: dict[Path, threading.Lock] = {}
_UMAP_BUILD_LOCKS_GUARD = threading.Lock()


def _umap_build_lock(cache_file: Path) -> threading.Lock:
    """The rebuild lock for one ``umap.npz``, created on first use.

    Never evicted: one lock object per album per process is nothing, and
    dropping one while a thread still holds it would let a later caller build
    a second, unrelated lock and defeat the exclusion.
    """
    key = cache_file.resolve()
    with _UMAP_BUILD_LOCKS_GUARD:
        return _UMAP_BUILD_LOCKS.setdefault(key, threading.Lock())

# Bump to discard every existing scan-reject cache once. Version 1 retires
# caches written while videos still went through the pixel gate, which could
# hold permanent rejections for perfectly good video files.
SCAN_REJECTS_VERSION = 1

# Process-wide gate around the GPU-using portion of indexing. Two concurrent
# albums each spinning up a CLIP/SigLIP encoder will OOM a typical 8-12 GiB
# card; this serializes them so the second album waits its turn. Created
# lazily on first use because asyncio.Semaphore wants a running event loop
# (the module imports cleanly into CLI tools that never start one).
_indexing_semaphore: asyncio.Semaphore | None = None


def _get_indexing_semaphore() -> asyncio.Semaphore:
    global _indexing_semaphore
    if _indexing_semaphore is None:
        _indexing_semaphore = asyncio.Semaphore(1)
    return _indexing_semaphore


# Process-wide gate around the file-traversal stage. The scan opens every
# candidate file's header for the dimension gate, so it is seek-bound (and
# GIL-bound); two albums scanning at once run far slower than back-to-back.
# Kept separate from _indexing_semaphore so one album's scan can still
# overlap another album's GPU encoding — that pairing is the useful pipeline.
_scan_semaphore: asyncio.Semaphore | None = None


def _get_scan_semaphore() -> asyncio.Semaphore:
    global _scan_semaphore
    if _scan_semaphore is None:
        _scan_semaphore = asyncio.Semaphore(1)
    return _scan_semaphore


def _l2_normalize(x: np.ndarray, axis: int = -1, eps: float = 1e-12) -> np.ndarray:
    """L2-normalize ``x`` along ``axis`` with an epsilon guard against zero vectors.

    Several call sites previously open-coded ``x / (norm + 1e-10)`` (or worse,
    no epsilon at all in ``find_duplicate_clusters``, which would NaN on any
    all-zero embedding). Funneling through one helper makes the epsilon
    consistent and the intent obvious.
    """
    norms = np.linalg.norm(x, axis=axis, keepdims=True)
    return x / (norms + eps)


def _normalized_filtered_embeddings(
    embeddings_path: Path,
    ignore_indices: list[int] | None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Open the .npz, drop ``ignore_indices``, and L2-normalize the survivors.

    Returns ``(normalized_vectors, valid_global_indices, filenames)``. When
    every row is masked out, ``normalized_vectors`` is empty (shape ``(0,)``)
    and the caller is expected to return early.
    """
    data = _open_npz_file(embeddings_path)
    embeddings = data["embeddings"]
    filenames = data["filenames"]

    valid_mask = np.ones(len(embeddings), dtype=bool)
    if ignore_indices:
        valid_mask[ignore_indices] = False
    valid_global_indices = np.where(valid_mask)[0]
    filtered = embeddings[valid_global_indices]

    if len(filtered) == 0:
        return filtered, valid_global_indices, filenames

    return _l2_normalize(filtered, axis=1), valid_global_indices, filenames


# The image-suffix allowlist. Canonically defined in ``media_types`` now that
# videos are also a media type; re-exported here because this name is what the
# file-serving guards in routers/search.py import.
#
# Note this is now the same object as IMAGE_EXTENSIONS, and a frozenset rather
# than the set it used to be — extending it in place no longer works, which is
# intentional: the walk captures it as a default argument at definition time,
# so a mutation would have silently failed to reach the walk anyway. Add new
# suffixes in media_types instead.
SUPPORTED_EXTENSIONS: frozenset[str] = IMAGE_EXTENSIONS


def describe_image_source(image_paths_or_dir: list[Path] | Path, limit: int = 3) -> str:
    """Compact, log-safe description of an indexing source.

    Directory albums pass one or a few directories, which are worth printing
    verbatim. InvokeAI-board albums pass thousands of explicit file paths —
    summarize those as a count plus their common parent instead of flooding
    the log.
    """
    if isinstance(image_paths_or_dir, Path):
        return str(image_paths_or_dir)
    paths = list(image_paths_or_dir)
    if len(paths) <= limit:
        return ", ".join(str(p) for p in paths)
    try:
        parent = os.path.commonpath([str(p) for p in paths])
    except ValueError:  # mixed drives / empty — no common anchor
        parent = "multiple locations"
    return f"{len(paths)} explicit paths under {parent}"


# =========================================================================
# FPS with Exclusion Support
# =========================================================================
def get_fps_indices_global(
    embeddings_path: Path,
    n_target: int,
    seed: int = 42,
    ignore_indices: list[int] = None,
) -> list[str]:
    """
    Select indices using Farthest Point Sampling to maximize diversity.

    Args:
        embeddings_path: Path to the .npz embeddings file.
        n_target: Number of images to select.
        seed: Random seed for reproducibility.
        ignore_indices: List of global indices to ignore/exclude.

    Returns:
        List of selected filenames.
    """
    vectors, valid_global_indices, filenames = _normalized_filtered_embeddings(
        embeddings_path, ignore_indices
    )
    n_samples = len(vectors)
    if n_samples == 0:
        return []
    if n_target >= n_samples:
        return filenames[valid_global_indices].tolist()

    # Standard FPS Logic on the FILTERED set
    rng = np.random.RandomState(seed)
    # Pick random index relative to the FILTERED set
    start_idx = rng.randint(0, n_samples)
    selected_local_indices = [start_idx]

    first_vector = vectors[start_idx].reshape(1, -1)
    min_dists = 1.0 - np.dot(vectors, first_vector.T).flatten()

    for _ in range(n_target - 1):
        next_idx = np.argmax(min_dists)
        selected_local_indices.append(next_idx)

        new_vector = vectors[next_idx].reshape(1, -1)
        dists_to_new = 1.0 - np.dot(vectors, new_vector.T).flatten()
        min_dists = np.minimum(min_dists, dists_to_new)

    # Map LOCAL filtered indices back to GLOBAL indices
    final_global_indices = valid_global_indices[selected_local_indices]

    return [filenames[i] for i in final_global_indices]


# =========================================================================
# K-Means with Exclusion Support
# =========================================================================
def get_kmeans_indices_global(
    embeddings_path: Path,
    n_target: int,
    seed: int = 42,
    ignore_indices: list[int] = None,
) -> list[str]:
    """
    Select indices using K-Means clustering to find representative images.

    Args:
        embeddings_path: Path to the .npz embeddings file.
        n_target: Number of images to select.
        seed: Random seed for reproducibility.
        ignore_indices: List of global indices to ignore/exclude.

    Returns:
        List of selected filenames.
    """
    vectors, valid_global_indices, filenames = _normalized_filtered_embeddings(
        embeddings_path, ignore_indices
    )
    n_samples = len(vectors)
    if n_samples == 0:
        return []
    if n_target >= n_samples:
        return filenames[valid_global_indices].tolist()

    # MiniBatchKMeans + n_init=1 are ~300x faster than the previous
    # KMeans(n_init=10) on CLIP-dim embeddings with n_target in the hundreds
    # (measured: 682s -> 2s for n_target=200, n_samples=85k, dim=768) and
    # land within ~0.5% of the same inertia. The Monte Carlo outer loop in
    # ``_compute_curation`` already aggregates per-run variance via voting,
    # so the single init costs us nothing in result quality. sklearn's
    # default batch_size (1024) and max_iter (100) are well-tuned here —
    # the custom batch_size we tried first was measurably slower.
    kmeans = MiniBatchKMeans(
        n_clusters=n_target,
        random_state=seed,
        n_init=1,
    )
    labels = kmeans.fit_predict(vectors)

    # One vectorized distance pass beats a per-cluster ``np.linalg.norm`` —
    # same total work, no Python-level loop over centroids for the heavy bit.
    dist_to_assigned = np.linalg.norm(vectors - kmeans.cluster_centers_[labels], axis=1)

    selected_local_indices = []
    for i in range(n_target):
        cluster_indices = np.where(labels == i)[0]
        if len(cluster_indices) == 0:
            continue
        best_local_idx = cluster_indices[np.argmin(dist_to_assigned[cluster_indices])]
        selected_local_indices.append(best_local_idx)

    # Map back to global
    final_global_indices = valid_global_indices[selected_local_indices]
    return [filenames[i] for i in final_global_indices]


def peek_encoder_spec(embeddings_path: Path) -> str:
    """Return the encoder model_id stored in an .npz, without loading heavy arrays.

    Falls back to ``LEGACY_ENCODER_SPEC`` for caches that predate the encoder
    swap layer (the original CLIP was the only option then). Not cached: the
    underlying file may be rewritten after a re-index, and a stale read could
    mask an encoder swap.
    """
    embeddings_path = Path(embeddings_path)
    with np.load(embeddings_path, allow_pickle=True) as data:
        if "model_id" in data.files:
            return str(data["model_id"])
    return LEGACY_ENCODER_SPEC


# Per-image arrays mutated by the delete/move rewrite paths. Every OTHER key
# in the .npz (model_id, embedding_dim, and anything added later) must be
# carried over verbatim when rewriting the file.
_PER_IMAGE_KEYS = frozenset({"filenames", "embeddings", "modification_times", "metadata"})


def _copy_non_per_image_keys(data: Any) -> dict[str, Any]:
    """Copy the non-per-image keys out of an open .npz for a rewrite.

    Dropping these on a rewrite silently strips the encoder stamp: the next
    reader falls back to ``LEGACY_ENCODER_SPEC`` and every search fails with
    :class:`EmbeddingCacheMismatch` until a full re-index.
    """
    return {key: data[key].copy() for key in data.files if key not in _PER_IMAGE_KEYS}


def _load_npz_file(embeddings_path: Path) -> dict[str, Any]:
    """Read one .npz index off disk and derive its sorted views.

    The uncached half of :data:`_open_npz_file` — call that instead unless
    you specifically want to bypass the cache. Uses a context manager so
    the file handle is released before we return.
    """
    embeddings_path = Path(embeddings_path).resolve()

    if not embeddings_path.exists():
        raise FileNotFoundError(f"Embeddings file {embeddings_path} does not exist.")

    # Use 'with' to ensure the file handle is closed
    with np.load(embeddings_path, allow_pickle=True) as data:
        filenames = data["filenames"].copy()
        raw_metadata = data["metadata"].copy()
        embeddings = data["embeddings"].copy()
        modification_times = data["modification_times"].copy()
        # Older caches predate the encoder swap layer; treat them as the legacy default.
        model_id = (
            str(data["model_id"])
            if "model_id" in data.files
            else LEGACY_ENCODER_SPEC
        )
        embedding_dim = (
            int(data["embedding_dim"])
            if "embedding_dim" in data.files
            else (int(embeddings.shape[1]) if embeddings.ndim == 2 and embeddings.size else 512)
        )

    # Pre-compute sorted order. ``np.lexsort`` is stable and uses ``filenames``
    # as a deterministic tiebreaker when modtimes collide (common: EXIF dates
    # are 1-second resolution, so bursts and batch copies tie). Plain
    # ``argsort`` defaults to quicksort, which is unstable — same data sorted
    # twice could yield different orders, silently invalidating any global
    # index a caller (bookmarks, back-stack, deletion) has held onto.
    sorted_indices = np.lexsort((filenames, modification_times))
    sorted_filenames = filenames[sorted_indices]
    filename_map = {fname: idx for idx, fname in enumerate(sorted_filenames)}

    return {
        "filenames": filenames,
        "metadata": raw_metadata,
        "embeddings": embeddings,
        "modification_times": modification_times,
        "sorted_modification_times": modification_times[sorted_indices],
        "sorted_filenames": sorted_filenames,
        "sorted_metadata": raw_metadata[sorted_indices],
        "filename_map": filename_map,
        "model_id": model_id,
        "embedding_dim": embedding_dim,
    }


class _NpzCacheInfo(NamedTuple):
    """``functools.lru_cache``-shaped stats, so existing callers still read."""

    hits: int
    misses: int
    maxsize: int
    currsize: int


class _NpzIndexCache:
    """Path-keyed cache of loaded ``.npz`` indexes.

    This was a ``functools.lru_cache`` until index reads moved onto worker
    threads (see :meth:`Embeddings.load_indexes`). Two things that
    ``lru_cache`` cannot express became load-bearing at that point:

    **One load per path at a time.** ``lru_cache`` does not dedupe in-flight
    calls, so N concurrent requests for an uncached album each ran a full
    ``np.load``. The event loop used to serialize them down to one; worker
    threads do not. Measured on a 50,000-image / 111 MB index: eight
    concurrent requests meant eight loads and 1.7 GB peak RSS, against one
    load and 0.26 GB for a single request. Latecomers now wait on the
    in-flight load and take its result.

    **Invalidation that outruns an in-flight load.** Whether a loaded
    snapshot may be cached depends on when the load *started*, not on when
    it finished: a reader that began before a rewrite is holding pre-rewrite
    data no matter how late it returns. Every :meth:`cache_clear` bumps a
    generation counter and a load stores its result only if the generation
    it started under is still current. ``lru_cache`` got this backwards --
    it *refuses* to overwrite a key that appeared while the wrapped call was
    running, so a stale reader that landed mid-reload won and the fresh
    value was silently dropped, leaving deleted images served forever.
    """

    def __init__(
        self,
        loader: Callable[[Path], dict[str, Any]],
        maxsize: int = 3,
    ) -> None:
        # Named ``__wrapped__`` for parity with the lru_cache this replaced:
        # tests reach through it to instrument the real load.
        self.__wrapped__ = loader
        self._maxsize = maxsize
        self._guard = threading.Lock()
        self._entries: OrderedDict[Path, dict[str, Any]] = OrderedDict()
        # One lock per index path. Never evicted, for the same reason as
        # _UMAP_BUILD_LOCKS: one lock per album per process is nothing, and
        # dropping one while a thread still held it would let the next
        # caller build a second, unrelated lock and defeat the exclusion.
        self._load_locks: dict[Path, threading.Lock] = {}
        self._generation = 0
        self._hits = 0
        self._misses = 0

    def __call__(self, embeddings_path: Path) -> dict[str, Any]:
        # Keyed on the path as given, like the lru_cache this replaced.
        # Resolving here would put a filesystem round-trip on every cache
        # hit -- /retrieve_image/ takes one per slide, and album paths can
        # be network mounts -- to dedupe spellings that no call site
        # actually produces. Invalidation does not need it either:
        # cache_clear() drops every entry, not one key.
        key = embeddings_path

        with self._guard:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                self._hits += 1
                return cached
            load_lock = self._load_locks.setdefault(key, threading.Lock())

        # Held across the load so concurrent callers queue behind it rather
        # than each running their own. cache_clear() deliberately does not
        # take this lock: a writer must never wait on a reader.
        with load_lock:
            with self._guard:
                cached = self._entries.get(key)
                if cached is not None:
                    # Filled by whoever held the lock before us.
                    self._entries.move_to_end(key)
                    self._hits += 1
                    return cached
                generation = self._generation
                self._misses += 1

            data = self.__wrapped__(embeddings_path)

            with self._guard:
                if generation == self._generation:
                    self._entries[key] = data
                    self._entries.move_to_end(key)
                    while len(self._entries) > self._maxsize:
                        self._entries.popitem(last=False)
                # Otherwise the index was rewritten while we were reading it.
                # Our caller still gets this snapshot -- it was valid when
                # asked for -- but it must not outlive the request.
            return data

    def cache_clear(self) -> None:
        """Drop every entry, and disqualify every load already in flight."""
        with self._guard:
            self._entries.clear()
            self._generation += 1

    def cache_info(self) -> _NpzCacheInfo:
        with self._guard:
            return _NpzCacheInfo(
                self._hits, self._misses, self._maxsize, len(self._entries)
            )


_open_npz_file = _NpzIndexCache(_load_npz_file)


class IndexResult(BaseModel):
    """
    Result of an indexing operation.
    Contains the embeddings, filenames, modification times, metadata, and any bad files encountered.
    """

    model_config = {"arbitrary_types_allowed": True}

    embeddings: np.ndarray
    umap_embeddings: np.ndarray | None = None  # UMAP embeddings, if created
    filenames: np.ndarray
    modification_times: np.ndarray
    metadata: np.ndarray
    bad_files: list[Path] = []
    # Default to the legacy spec because IndexResult.model_id is also the
    # value stamped into .npz files, and an unspecified value here typically
    # means we're constructing one from a legacy cache that has no model_id.
    model_id: str = LEGACY_ENCODER_SPEC
    embedding_dim: int = 512


class _ExistingIndex(NamedTuple):
    """Snapshot of the arrays loaded from a saved ``.npz`` index.

    Used by both ``update_index`` and ``update_index_async`` so the load +
    encoder-spec mismatch check lives in one place.
    """

    embeddings: np.ndarray
    filenames: np.ndarray
    modification_times: np.ndarray
    metadata: np.ndarray
    model_id: str
    embedding_dim: int


# The images/videos filter the UI offers. "both" is the absence of a filter.
MediaFilter = Literal["both", "images", "videos"]


def media_filter_mask(filenames: Any, media_filter: str) -> np.ndarray | None:
    """Boolean mask over ``filenames`` of the rows ``media_filter`` keeps.

    ``None`` when the filter keeps everything, so callers can skip the masking
    step entirely for the common case. Anything other than ``"images"`` or
    ``"videos"`` counts as "both": the filter is a narrowing, and an
    unrecognised value must fail open rather than hide the whole album.
    """
    if media_filter not in ("images", "videos"):
        return None
    videos = np.fromiter(
        (is_video(Path(str(f))) for f in filenames), dtype=bool, count=len(filenames)
    )
    return videos if media_filter == "videos" else ~videos


def _tile_dir_is_shared(manager, album_key: str, album) -> bool:
    """Does another album keep its tiles in the same directory as this one?

    The tile cache is addressed by index directory, not by album key like the
    stills and the converted copies — two albums whose index files sit side by
    side therefore share one tile directory, and each one's keep-set omits the
    other's images. Sweeping would delete the neighbour's live tiles on every
    index save. They regenerate on the next request, so this is wasted work
    rather than breakage, but it is still a false positive and this code
    deletes files: skip the sweep instead, and let those tiles be reclaimed
    when the album is deleted.
    """
    if not album.index:
        return False
    tiles = thumbnail_dir(Path(album.index))
    for other_key, other in manager.get_albums().items():
        if other_key == album_key or not other.index:
            continue
        if thumbnail_dir(Path(other.index)) == tiles:
            logger.debug(
                f"Album '{album_key}' shares its tile directory with "
                f"'{other_key}'; skipping the thumbnail sweep"
            )
            return True
    return False


class Embeddings(BaseModel):
    """
    A class to handle image embeddings using CLIP.
    This class provides methods to index images, update embeddings, and search for similar images.
    """

    embeddings_path: Path = Path("clip_image_embeddings.npz")
    # Embeddings is normally constructed by the router with an explicit
    # encoder_spec from the album config. The default only applies when
    # callers (tests, scripts) instantiate it bare; in that case they're
    # almost certainly trying to read existing data, which on this codebase
    # means a legacy-CLIP cache.
    encoder_spec: str = LEGACY_ENCODER_SPEC
    # Minimum width AND height (in pixels) for an image to be indexed; smaller
    # images are treated as thumbnails and skipped during the scan. 256 is the
    # smallest patch grid the bundled CLIP/SigLIP variants encode without
    # heavy upscaling. Default mirrors the Album field default in config.py.
    min_image_dimension: int = 256
    min_image_bytes: int = DIMENSION_REJECT_MIN_BYTES
    # Album this index belongs to, used to address the per-album video-frame
    # cache. Optional because the CLI entry points build an Embeddings from a
    # bare .npz path with no album behind it; videos still index there, their
    # stills just aren't persisted and get re-extracted on demand.
    album_key: str | None = None

    def __init__(self, **data):
        """Ensure embeddings_path is always resolved to prevent cache key mismatches."""
        if "embeddings_path" in data:
            data["embeddings_path"] = Path(data["embeddings_path"]).resolve()
        super().__init__(**data)

    def _build_encoder(self) -> ImageTextEncoder:
        """Construct the encoder for this album from its spec."""
        return build_encoder(self.encoder_spec, cache_dir=self._clip_root())

    def _check_cache_compatibility(
        self, data: dict[str, Any], encoder: ImageTextEncoder
    ) -> None:
        """Raise EmbeddingCacheMismatch if the .npz was built with a different encoder."""
        stored = str(data.get("model_id", LEGACY_ENCODER_SPEC))
        if stored != encoder.model_id:
            raise EmbeddingCacheMismatch(
                stored, encoder.model_id, str(self.embeddings_path)
            )

    @staticmethod
    def _cleanup_cuda_memory(device: str) -> None:
        """
        Clean up CUDA memory by clearing cache and forcing garbage collection.

        This completely frees GPU VRAM to ensure it returns to zero (or minimal baseline)
        after operations. The model will need to be reloaded on subsequent operations,
        but this ensures GPU memory is available for other processes.

        Note: A baseline CUDA context (~188 MiB) may remain after first GPU use.
        This is a PyTorch/CUDA limitation and cannot be freed without ending the process.

        Args:
            device: The device string ("cuda" or "cpu")
        """
        if device == "cuda":
            try:
                # Synchronize to ensure all CUDA operations are complete
                torch.cuda.synchronize()
                # Empty the CUDA cache
                torch.cuda.empty_cache()
                # Force garbage collection to clean up Python references
                gc.collect()
                # Empty cache again after GC to catch any newly freed memory
                torch.cuda.empty_cache()
            except RuntimeError as e:
                # Log but don't crash if CUDA operations fail
                logger.warning(f"CUDA cleanup failed: {e}")

    def _passes_dimension_gate(self, path: Path, st: os.stat_result | None = None) -> bool:
        """Return True if ``path``'s pixel dimensions are >= ``min_image_dimension``.

        The gate has three bands, decided from a stat where possible because
        a stat is far cheaper than a header open (~200ms per open on a
        network mount):

        - smaller than the album's ``min_image_bytes`` (0 disables) —
          reject on byte size alone. At the 8 KB default this measured a
          ~0.15% false-negative rate against a real library.
        - larger than :data:`DIMENSION_PROBE_MAX_BYTES` — pass on byte size
          alone; files that big are effectively never below the (default
          256px) pixel gate, and a rare false accept just indexes a small
          image, which is harmless.
        - in between — read the image header via ``Image.open(...).size``;
          PIL does not decode pixels until they're accessed, so this is a
          few-KB read per file. Unreadable / corrupt files return False and
          are logged at debug level (they'd fail at encoding time anyway and
          would land in ``bad_files`` there; here we just keep the scan log
          quiet).

        The byte and pixel thresholds are independent album settings,
        surfaced side by side in the album editor; either can be disabled.
        Callers that already stat'ed the file pass the result as ``st``.
        """
        # Videos bypass the gate entirely. Its bands are image heuristics: the
        # middle band opens the file with ``Image.open(path).size``, which
        # raises on a video, and the caller memoizes that ``False`` into
        # scan_rejects.npz keyed by (size, mtime) — so a video rejected once
        # would stay invisible until the file itself changed, with no UI to
        # clear it. An explicit early return is the point, not an accident of
        # the byte bands: most real videos exceed the probe ceiling and would
        # pass on size alone, so the bug would never reproduce in manual
        # testing with real footage, only with small clips.
        #
        # Nor is the pixel gate applied after extraction: a 240p home video is
        # legitimately worth indexing.
        if is_video(path):
            return True

        min_dim = self.min_image_dimension
        byte_floor = self.min_image_bytes
        pixel_gate_active = min_dim > 1
        if not pixel_gate_active and byte_floor <= 0:
            return True
        try:
            if st is None:
                st = path.stat()
            if byte_floor > 0 and st.st_size < byte_floor:
                return False
            if not pixel_gate_active or st.st_size > DIMENSION_PROBE_MAX_BYTES:
                return True
        except OSError as e:
            logger.debug(f"Skipping unstattable image during scan: {path}: {e}")
            return False
        try:
            with Image.open(path) as im:
                width, height = im.size
        except Exception as e:
            logger.debug(f"Skipping unreadable image during scan: {path}: {e}")
            return False
        return width >= min_dim and height >= min_dim

    def last_updated_path(self) -> Path:
        return self.embeddings_path.parent / LAST_UPDATED_FILENAME

    def _touch_last_updated(self) -> None:
        """Record that an index create/update operation completed (see
        :data:`LAST_UPDATED_FILENAME`). Failures only cost UI accuracy."""
        try:
            path = self.last_updated_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        except OSError as e:
            logger.warning(f"Could not record index update time: {e}")

    def _scan_rejects_path(self) -> Path:
        return self.embeddings_path.parent / SCAN_REJECTS_FILENAME

    def _load_scan_rejects(self) -> dict[str, tuple[int, float]]:
        """Load the gate-rejection cache: compare-key -> (size, mtime).

        Returns an empty dict when the sidecar is absent, unreadable, or was
        written under different gate thresholds (the verdicts it memoizes
        would no longer hold).
        """
        path = self._scan_rejects_path()
        if not path.exists():
            return {}
        try:
            with np.load(path) as data:
                if (
                    int(data["min_dim"]) != self.min_image_dimension
                    or int(data["min_bytes"]) != self.min_image_bytes
                ):
                    return {}
                # A cache written before videos bypassed the gate can hold
                # permanent rejections for them: the gate opened the file with
                # PIL, that raised, and the verdict was memoized against
                # (size, mtime). Since those only change if the file itself
                # does, such a video would stay invisible forever with no UI
                # to clear it. Discarding the whole cache once on version
                # change is cheap — it only costs one re-probe per file.
                version = (
                    int(data["cache_version"]) if "cache_version" in data.files else 0
                )
                if version != SCAN_REJECTS_VERSION:
                    return {}
                return {
                    str(key): (int(size), float(mtime))
                    for key, size, mtime in zip(
                        data["keys"], data["sizes"], data["mtimes"], strict=True
                    )
                }
        except Exception as e:
            logger.warning(f"Ignoring unreadable scan-reject cache {path}: {e}")
            return {}

    def _save_scan_rejects(self, rejects: dict[str, tuple[int, float]]) -> None:
        """Persist the gate-rejection cache; failures only cost speed, not
        correctness, so they're logged and swallowed."""
        path = self._scan_rejects_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_savez(
                path,
                keys=np.array(list(rejects.keys()), dtype=str),
                sizes=np.array([v[0] for v in rejects.values()], dtype=np.int64),
                mtimes=np.array([v[1] for v in rejects.values()], dtype=np.float64),
                min_dim=np.int64(self.min_image_dimension),
                min_bytes=np.int64(self.min_image_bytes),
                cache_version=np.int64(SCAN_REJECTS_VERSION),
            )
        except OSError as e:
            logger.warning(f"Could not save scan-reject cache {path}: {e}")

    def get_image_files_from_directory(
        self,
        directory: Path,
        exts: AbstractSet[str] = INDEXABLE_EXTENSIONS,
        progress_callback: Callable | None = None,
        update_interval: int = 100,
        apply_dimension_gate: bool = True,
        reject_sink: dict[str, tuple[int, float]] | None = None,
    ) -> list[Path]:
        """
        Recursively collect all image files from a directory.

        Hidden (dot-prefixed) subdirectories and those named in
        :data:`EXCLUDED_SCAN_DIRS` (thumbnail caches and our own
        ``photomap_index``) are pruned from the walk entirely. The album
        root itself is exempt, so an album may point at a hidden directory.

        With ``apply_dimension_gate`` (the default), each candidate file
        under :data:`DIMENSION_PROBE_MAX_BYTES` has its header opened to
        read pixel dimensions; images with either dimension below
        ``self.min_image_dimension`` are skipped. Pass
        ``apply_dimension_gate=False`` to collect by extension only — the
        update path does this and probes just the files not already indexed.

        Args:
            directory: Directory to scan
            exts: File extensions to include
            progress_callback: Optional callback function(count, message) for progress updates
            update_interval: How often to call progress_callback (every N files found)
            apply_dimension_gate: Probe pixel dimensions during the walk
            reject_sink: When given, gate-rejected files are recorded here as
                compare-key -> (size, mtime) so they can be persisted to the
                scan-reject cache and skipped on later scans
        """
        logger.info(f"Scanning directory {directory} for image files...")
        image_files = []
        files_checked = 0
        skipped_too_small = 0
        gate_active = apply_dimension_gate and (self.min_image_dimension > 1 or self.min_image_bytes > 0)

        for root, dirs, files in os.walk(directory):
            # Prune hidden dirs (app caches — see EXCLUDED_SCAN_DIRS note),
            # thumbnail caches, and our own index dir from the walk. The
            # album root itself is never pruned, only subdirectories.
            dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() not in EXCLUDED_SCAN_DIRS]
            for file in [Path(x) for x in files]:
                files_checked += 1

                if file.suffix.lower() not in exts:
                    continue
                full = Path(root, file)
                if not gate_active:
                    image_files.append(full.resolve())
                else:
                    st = None
                    try:
                        st = full.stat()
                    except OSError as e:
                        logger.debug(f"Skipping unstattable image during scan: {full}: {e}")
                    if st is not None and self._passes_dimension_gate(full, st):
                        image_files.append(full.resolve())
                    else:
                        skipped_too_small += 1
                        if reject_sink is not None and st is not None:
                            reject_sink[self._path_compare_key(full.resolve())] = (
                                st.st_size,
                                st.st_mtime,
                            )

                # Provide progress updates at regular intervals
                if progress_callback and files_checked % update_interval == 0:
                    progress_callback(
                        len(image_files),
                        f"Traversing image files... {len(image_files)} found",
                    )

        if skipped_too_small:
            logger.info(
                f"Skipped {skipped_too_small} image(s) under "
                f"{self.min_image_dimension}px in either dimension."
            )

        # Final update with total count
        if progress_callback:
            progress_callback(
                len(image_files),
                f"File traversal complete - {len(image_files)} images found",
            )

        return image_files

    def get_image_files(
        self,
        image_paths_or_dir: list[Path] | Path,
        exts: AbstractSet[str] = INDEXABLE_EXTENSIONS,
        progress_callback: Callable | None = None,
        apply_dimension_gate: bool = True,
        reject_sink: dict[str, tuple[int, float]] | None = None,
    ) -> list[Path]:
        """
        Get a list of image file paths from a directory or a list of image paths.

        Args:
            image_paths_or_dir (list of str or str): List of image paths or a directory path.
            progress_callback: Optional callback function for progress updates
            apply_dimension_gate: Probe pixel dimensions during the scan (see
                ``get_image_files_from_directory``)
            reject_sink: Collects gate-rejected files (see
                ``get_image_files_from_directory``)

        Returns:
            list of Path: List of image file paths.
        """
        logger.info("get_image_files called with progress_callback")
        if isinstance(image_paths_or_dir, Path):
            # If it's a single Path object, treat it as a directory
            images = self.get_image_files_from_directory(
                image_paths_or_dir,
                exts,
                progress_callback,
                apply_dimension_gate=apply_dimension_gate,
                reject_sink=reject_sink,
            )
        elif isinstance(image_paths_or_dir, list):
            images = []
            skipped_too_small = 0
            for p in image_paths_or_dir:
                if p.is_dir():
                    images.extend(
                        self.get_image_files_from_directory(
                            p,
                            exts,
                            progress_callback,
                            apply_dimension_gate=apply_dimension_gate,
                            reject_sink=reject_sink,
                        )
                    )
                elif p.suffix.lower() in exts:
                    if not apply_dimension_gate or self._passes_dimension_gate(p):
                        images.append(p)
                    else:
                        skipped_too_small += 1
            # Mirror the directory-scan path: an explicit file list (e.g. an
            # InvokeAI board album) silently dropped sub-threshold/unreadable
            # images, which made indexed-vs-source count mismatches a mystery.
            if skipped_too_small:
                logger.info(
                    f"Skipped {skipped_too_small} image(s) under "
                    f"{self.min_image_dimension}px in either dimension."
                )
        else:
            raise ValueError("Input must be a Path object or a list of Paths.")
        return images

    def _get_modification_time(self, metadata: dict) -> float | None:
        """
        Extract the modification time from image metadata.
        If no valid EXIF date is found, use the file's last modified time.
        """
        # Check for common EXIF date fields
        date_fields = ["DateTimeOriginal", "DateTimeDigitized", "DateTime"]
        for field in date_fields:
            if field in metadata:
                date_str = metadata[field]
                try:
                    # EXIF date format is "YYYY:MM:DD HH:MM:SS"
                    dt = datetime.strptime(date_str, "%Y:%m:%d %H:%M:%S")
                    return dt.timestamp()
                except ValueError:
                    logger.warning(f"Invalid {field} format: {date_str}")
                    continue

        # No usable EXIF date found, so return None
        return None

    def _process_single_image(
        self, image_path: Path, encoder: ImageTextEncoder
    ) -> tuple[np.ndarray | None, float | None, dict | None]:
        """
        Process a single image and return its embedding, modification time, and metadata.

        Returns:
            tuple: (embedding, modification_time, metadata) or (None, None, None) if failed
        """
        try:
            pil_image = Image.open(image_path)
            pil_image = ImageOps.exif_transpose(pil_image)
            pil_image = pil_image.convert("RGB")

            # Get file metadata
            metadata = self.extract_image_metadata(pil_image)

            # Try to get the image creation/modification time from EXIF data
            modification_time = self._get_modification_time(metadata)
            if modification_time is None:
                modification_time = image_path.stat().st_mtime

            embedding = encoder.encode_images([pil_image])[0]

            return embedding, modification_time, metadata
        except Exception as e:
            logger.error(f"Error processing {image_path}: {e}")
            return None, None, None

    def _clip_root(self) -> str | None:
        """Root directory for CLIP model caching (None = use the default cache)."""
        return None

    def _load_video(self, video_path: Path) -> tuple[Image.Image, float, dict] | None:
        """Extract a video's still frame, cache it, and describe the video.

        Returns the same shape as :meth:`_load_image` so the batch encoder
        treats a video exactly like a photo from here on. ``None`` on any
        failure — the caller already records that as a ``bad_file`` and moves
        on, so "skip with a warning, never abort" is the pre-existing
        contract rather than something new.

        Thread-safe: each call spawns and owns its own ffmpeg process.
        """
        try:
            extracted = extract_video_frame(video_path)
            if extracted is None:
                return None
            frame, info = extracted

            # Persist the still so the grid, slideshow poster and UMAP
            # thumbnails have something to show without re-running ffmpeg.
            # Extraction happens here, at index time, and never in a request
            # handler — a lazy path would spawn dozens of concurrent ffmpeg
            # processes on the first grid paint, with no timeout, no cancel
            # and nowhere to surface a warning.
            if self.album_key:
                VideoFrameCache(self.album_key).store(video_path, frame)

            # An InvokeAI-generated MP4 carries the same flat generation
            # record a generated PNG carries in its text chunks, so it is
            # stored at the top level of the metadata dict exactly as the
            # image path stores it — the drawer's Invoke renderer then needs
            # no video-specific knowledge of where the record lives.
            #
            # Videos indexed before this existed have no record and will not
            # gain one until they are re-indexed; nothing re-reads metadata
            # for a file whose mtime has not moved. In practice that costs
            # nothing, because InvokeAI only began embedding the record in
            # v7 and every video old enough to be affected never had one.
            metadata = MetadataExtractor.extract_video_metadata(video_path)
            # The reserved key wins: a generation record that happened to
            # carry it must not displace the probe dict every downstream
            # consumer keys off.
            metadata[VIDEO_METADATA_KEY] = info.model_dump()
            # Videos carry no EXIF for _get_modification_time to read.
            return frame, video_path.stat().st_mtime, metadata
        except Exception as e:
            logger.error(f"Error processing video {video_path}: {e}")
            return None

    def _load_image(self, image_path: Path) -> tuple[Image.Image, float, dict] | None:
        """Open an image and extract modtime + metadata. Returns None on failure.

        Videos are dispatched to :meth:`_load_video`, which returns the same
        shape, so everything downstream of here is media-agnostic.

        Thread-safe: PIL decoders release the GIL during native I/O and the
        helpers used here don't share mutable state.
        """
        if is_video(image_path):
            return self._load_video(image_path)
        try:
            pil = Image.open(image_path)
            pil = ImageOps.exif_transpose(pil)
            pil = pil.convert("RGB")
            metadata = self.extract_image_metadata(pil)
            modification_time = self._get_modification_time(metadata)
            if modification_time is None:
                modification_time = image_path.stat().st_mtime
            return pil, modification_time, metadata
        except Exception as e:
            logger.error(f"Error processing {image_path}: {e}")
            return None

    def _process_images_batch(
        self,
        image_paths: list[Path],
        progress_callback: Callable | None = None,
        batch_size: int = 1,
        num_workers: int = 1,
        download_callback: Callable | None = None,
    ) -> IndexResult:
        """
        Process a batch of images and return IndexResult.

        Args:
            image_paths: List of image paths to process
            progress_callback: Optional callback function(index, total, message) for progress updates
            batch_size: Number of images encoded per forward pass. Default 1 preserves
                the per-image behavior; larger values amortize per-call overhead but
                use more GPU memory.
            num_workers: Number of CPU threads loading and pre-extracting metadata in
                parallel. Default 1 keeps the legacy serial path. >1 enables a
                bounded producer/consumer pipeline so the GPU stays fed while images
                decode concurrently.
            download_callback: Optional callback(downloaded, total, desc) invoked with
                byte progress while the encoder weights are downloaded on first use.
                ``None`` (the CLI/sync path) leaves tqdm's console output untouched.
        """
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1 (got {batch_size})")
        if num_workers < 1:
            raise ValueError(f"num_workers must be >= 1 (got {num_workers})")

        with capture_download_progress(download_callback):
            encoder = self._build_encoder()
        embedding_dim = encoder.embedding_dim

        embeddings: list[np.ndarray] = []
        filenames: list[str] = []
        modification_times: list[float] = []
        metadatas: list[dict] = []
        bad_files: list[Path] = []

        total_images = len(image_paths)

        buf_paths: list[Path] = []
        buf_images: list[Image.Image] = []
        buf_modtimes: list[float] = []
        buf_metadatas: list[dict] = []

        def keep(j: int, path: Path, embedding) -> None:
            embeddings.append(embedding)
            filenames.append(path.resolve().as_posix())
            modification_times.append(buf_modtimes[j])
            metadatas.append(buf_metadatas[j])

        def flush() -> None:
            if not buf_images:
                return
            try:
                batch_emb = encoder.encode_images(buf_images)
            except Exception as e:
                # Retry the batch one item at a time so a single hostile
                # image costs only itself. Extracted video frames are the
                # first realistic source of such an image, and losing a whole
                # batch of unrelated photos to one of them would be a
                # confusing, hard-to-attribute data loss.
                logger.warning(
                    f"Error encoding batch of {len(buf_images)} images ({e}); "
                    "retrying them individually."
                )
                for j, path in enumerate(buf_paths):
                    try:
                        single = encoder.encode_images([buf_images[j]])
                    except Exception as inner:
                        logger.error(f"Error encoding {path}: {inner}")
                        bad_files.append(path)
                    else:
                        keep(j, path, single[0])
            else:
                for j, path in enumerate(buf_paths):
                    keep(j, path, batch_emb[j])
            buf_paths.clear()
            buf_images.clear()
            buf_modtimes.clear()
            buf_metadatas.clear()

        def consume(i: int, image_path: Path, loaded: tuple | None) -> None:
            if progress_callback:
                progress_callback(i, total_images, f"Processing {image_path.name}")
            if loaded is None:
                bad_files.append(image_path)
                return
            pil, modtime, metadata = loaded
            buf_paths.append(image_path)
            buf_images.append(pil)
            buf_modtimes.append(modtime)
            buf_metadatas.append(metadata)
            if len(buf_images) >= batch_size:
                flush()

        try:
            if num_workers == 1:
                # Serial path — preserves legacy behavior exactly.
                for i, image_path in enumerate(image_paths):
                    consume(i, image_path, self._load_image(image_path))
            else:
                # Parallel CPU loaders feeding the (single) GPU consumer in order.
                # Bounded sliding window keeps memory in check on huge collections.
                queue_capacity = num_workers * 2 + batch_size
                it = enumerate(image_paths)
                window: deque[tuple[int, Path, Any]] = deque()
                with ThreadPoolExecutor(
                    max_workers=num_workers, thread_name_prefix="img-loader"
                ) as pool:
                    for _ in range(queue_capacity):
                        try:
                            i, path = next(it)
                        except StopIteration:
                            break
                        window.append((i, path, pool.submit(self._load_image, path)))

                    while window:
                        i, path, fut = window.popleft()
                        consume(i, path, fut.result())
                        try:
                            ni, npath = next(it)
                        except StopIteration:
                            continue
                        window.append((ni, npath, pool.submit(self._load_image, npath)))
            flush()
        finally:
            device = encoder.device
            encoder.close()
            self._cleanup_cuda_memory(device)

        umap_embeddings = self.create_umap_index(
            np.array(embeddings) if embeddings else np.empty((0, embedding_dim))
        )

        return IndexResult(
            embeddings=np.array(embeddings) if embeddings else np.empty((0, embedding_dim)),
            filenames=np.array(filenames),
            modification_times=np.array(modification_times),
            metadata=np.array(metadatas, dtype=object),
            umap_embeddings=umap_embeddings,
            bad_files=bad_files,
            model_id=encoder.model_id,
            embedding_dim=embedding_dim,
        )

    async def _process_images_batch_async(
        self,
        image_paths: list[Path],
        album_key: str,
        batch_size: int = DEFAULT_BATCH_SIZE,
        num_workers: int = DEFAULT_NUM_WORKERS,
    ) -> IndexResult:
        """Run the batched/parallel pipeline off the event loop.

        The sync :meth:`_process_images_batch` already overlaps CPU loading
        across threads, so delegating to it via ``asyncio.to_thread`` keeps
        the FastAPI event loop fully responsive while indexing runs.

        Serialized by :data:`_indexing_semaphore` so two concurrent album
        indexes don't both hold an encoder in VRAM at the same time.

        The progress callback also enforces cooperative cancellation: when
        ``progress_tracker.is_cancel_requested(album_key)`` becomes True the
        callback raises :class:`IndexingCancelled`, which the
        ``_process_images_batch`` worker propagates back out so the rest of
        the dataset isn't encoded and no partial index is written. The
        per-image callback boundary is fine-grained enough to keep
        cancel-to-stop latency well below a second on a typical GPU.
        """

        def progress_cb(i: int, total: int, message: str) -> None:
            if progress_tracker.is_cancel_requested(album_key):
                raise IndexingCancelled("Indexing cancelled by user")
            # The first encode marks the end of any model-download phase; flip
            # the status back to INDEXING (a no-op when nothing was downloaded).
            if i == 0:
                progress_tracker.begin_indexing(album_key, total)
            progress_tracker.update_progress(album_key, i, message)

        def download_cb(downloaded: int, total: int | None, desc: str) -> None:
            progress_tracker.report_download(album_key, downloaded, total)

        async with _get_indexing_semaphore():
            return await asyncio.to_thread(
                self._process_images_batch,
                image_paths,
                progress_cb,
                batch_size,
                num_workers,
                download_cb,
            )

    def _save_embeddings(self, index_result: IndexResult) -> None:
        """Save embeddings to disk and clear cache."""
        logger.info(f"Saving embeddings to {self.embeddings_path}")
        atomic_savez(
            self.embeddings_path,
            embeddings=index_result.embeddings,
            filenames=index_result.filenames,
            modification_times=index_result.modification_times,
            metadata=index_result.metadata,
            model_id=np.array(index_result.model_id),
            embedding_dim=np.array(index_result.embedding_dim),
        )

        # Clear cache after saving
        _open_npz_file.cache_clear()

        self._prune_per_album_caches(
            index_result.filenames, index_result.modification_times
        )

    @staticmethod
    def _register_unreadable_files_warning(
        album_key: str, result: "IndexResult | None"
    ) -> None:
        """Queue the "N files were skipped" notice for this run's completion.

        Files that could not be read at all were collected in ``bad_files`` and
        reported nowhere — the user just saw a smaller count than expected.
        Videos make it far more likely (a truncated download, a codec ffmpeg
        cannot handle), so it needs surfacing.

        This has to run *before* ``complete_operation``, which is what folds
        pending notices into the ProgressInfo the poller reads and clears the
        queue. Registering it afterwards — from the router, once the index call
        has returned — left the notice stranded in the queue: never shown for
        this run, and silently attached to whichever run completed next.
        """
        if result is None or not result.bad_files:
            return
        count = len(result.bad_files)
        noun, verb = ("file", "was") if count == 1 else ("files", "were")
        message = f"{count} {noun} could not be read and {verb} skipped."

        # On a platform with no ffmpeg binary *every* video fails, and the
        # generic notice above sends the user hunting for corrupt files that
        # are in fact fine. Naming the cause is the difference between "my
        # videos are broken" and "this machine needs ffmpeg".
        #
        # ``ffmpeg_known_unavailable`` rather than ``ffmpeg_exe()``: this runs
        # on the asyncio event loop (both callers are ``async def``), and
        # ffmpeg_exe can stat a hung network mount or spawn an untimed
        # ``ffmpeg -version``. It only reports the probe every video failure
        # already performed on a worker thread.
        #
        # Worded as what this process observed, not as a claim about the
        # machine: imageio memoizes its own negative, so a binary that exists
        # but could not be executed once (an AV scanner holding a freshly
        # unpacked ffmpeg.exe) stays unavailable for the process lifetime, and
        # "there is no ffmpeg here" would be a lie to someone who can see it.
        videos = sum(1 for path in result.bad_files if is_video(path))
        if videos and ffmpeg_known_unavailable():
            video_noun = "video" if videos == 1 else "videos"
            if videos == count:
                message = (
                    f"{count} {video_noun} could not be indexed and {verb} "
                    "skipped: PhotoMapAI could not find a working ffmpeg."
                )
            else:
                # Plural here is independent of ``verb``: the mixed branch
                # always has count >= 2, but ``videos`` can still be 1.
                needs = "needs" if videos == 1 else "need"
                message = (
                    f"{count} {noun} could not be read and {verb} skipped, "
                    f"including {videos} {video_noun} that {needs} ffmpeg, "
                    "which PhotoMapAI could not find."
                )

        progress_tracker.add_completion_warning(album_key, message)
        logger.warning(
            f"Skipped {count} unreadable {noun} in album '{album_key}': "
            + ", ".join(p.name for p in result.bad_files[:5])
            + ("…" if count > 5 else "")
        )

    def _prune_per_album_caches(self, filenames, modification_times) -> None:
        """Drop cached stills, tiles and converted copies the index has dropped.

        One sweep here replaces what would otherwise be seven separate
        cleanups — mtime changes, moves, copies, single and batch deletes, and
        files removed outside the app all leave orphans behind, and each would
        need its own hook. Running at save time means it runs exactly when the
        index is authoritative.

        Failures only waste disk, so they are logged and swallowed.
        """
        if not self.album_key:
            return
        # Each sweep is independent. These used to `return` when their own
        # directory was absent, which aborted the whole method: an album with
        # no cached stills — every all-photo album, and any album whose frame
        # cache had been cleared — silently never had its converted copies
        # swept either, and those are whole movies rather than single JPEGs.
        try:
            cache = VideoFrameCache(self.album_key)
            if cache.directory.is_dir():
                keep = {
                cache.key_for(Path(str(name)), float(mtime))
                    for name, mtime in zip(filenames, modification_times, strict=False)
                    if is_video(Path(str(name)))
                }
                removed = cache.prune(keep)
                if removed:
                    logger.info(f"Removed {removed} stale video frame(s) from the cache")
        except Exception as e:
            logger.warning(f"Could not prune the video frame cache: {e}")

        # The reduced tiles need it too, and they are the only one of the three
        # with no other reclaim path at all: the route rewrites a tile in
        # place when its source changes, so an unchanged path keeps one
        # filename forever, but a deleted or renamed file — or a video whose
        # frame-selection generation has moved — leaves tiles nothing will
        # ever ask for again. Keyed on the album-relative path rather than the
        # absolute one, and on a digest prefix rather than a whole filename,
        # because one live image legitimately has several tiles (a 128px one
        # for the back flyout, 256px for the UMAP popup, a coloured one for
        # the landmark overlay).
        try:
            # Imported here rather than at module scope: config reaches the
            # encoder registry, and this module is on that path.
            from .config import get_config_manager

            manager = get_config_manager()
            album = manager.get_album(self.album_key)
            if album and not _tile_dir_is_shared(manager, self.album_key, album):
                # The album's own index path, not self.embeddings_path, which
                # __init__ resolves — the route builds the directory from the
                # unresolved config value, and through a symlinked album root
                # the two parents are different directories.
                tiles = thumbnail_dir(Path(album.index))
                if tiles.is_dir():
                    keep_tiles = keep_hashes_for(filenames, album.image_paths, is_video)
                    removed = prune_thumbnails(tiles, keep_tiles)
                    if removed:
                        logger.info(f"Removed {removed} stale thumbnail(s) from the cache")
        except Exception as e:
            logger.warning(f"Could not prune the thumbnail cache: {e}")

        # The converted copies need the same sweep, and for a stronger reason:
        # each one is a whole movie rather than a single JPEG, and the only
        # other thing that reclaims them is a global byte budget that is not
        # checked until some unrelated conversion finishes. Keyed differently
        # from the frame cache (exact case), so the keep set is rebuilt rather
        # than shared.
        try:
            transcodes = TranscodeCache(self.album_key)
            if transcodes.directory.is_dir():
                keep_converted = {
                transcodes.key_for(Path(str(name)), float(mtime))
                    for name, mtime in zip(filenames, modification_times, strict=False)
                    if is_video(Path(str(name)))
                }
                removed = transcodes.prune(keep_converted)
                if removed:
                    logger.info(
                        f"Removed {removed} stale converted video(s) from the cache"
                    )
        except Exception as e:
            logger.warning(f"Could not prune the video conversion cache: {e}")

    @staticmethod
    def _path_compare_key(p: Path) -> str:
        """Canonical key for the new-vs-missing diff in
        :meth:`_get_new_and_missing_images`.

        Returns the casefolded posix-form of the path. Casefolding is what
        lets the diff stay correct on **case-insensitive filesystems**
        (Windows NTFS by default, macOS HFS+ and case-insensitive APFS):
        when an image is stored in the cache as ``Photo.JPG`` and later
        scanned from disk as ``photo.jpg``, plain Path equality treats
        them as different entries — both as new (re-encoded) and as
        missing (orphaned in the cache).

        Trade-off on case-sensitive Linux: two files in the same
        directory whose names differ only in case (``IMG.jpg`` and
        ``img.jpg``) collapse to a single index entry. That collision is
        rare and harmless — the same image will simply be indexed once
        instead of twice — and is far less destructive than the silent
        double-encoding the previous Path-equality diff produced on the
        majority of user platforms.
        """
        return p.as_posix().casefold()

    def _get_new_and_missing_images(
        self,
        image_paths_or_dir: list[Path] | Path,
        existing_filenames: np.ndarray,
        progress_callback: Callable | None = None,
        check_progress_callback: Callable | None = None,
    ) -> tuple[set[Path], set[Path]]:
        """Determine which images are new and which are missing.

        The traversal collects candidates by extension only; the pixel
        dimension gate runs afterwards, and only on files not already in the
        index. Already-indexed files passed the gate when first indexed, so
        re-probing all of them on every update paid the scan's dominant cost
        (a per-file header open) for zero information.

        Files the gate has already rejected are remembered in the scan-reject
        cache with their size/mtime; while those match, later scans dismiss
        them on the stat alone. Without this, a rejected file (e.g. a NAS
        thumbnail) would look "new" — and be re-opened — on every update.

        ``check_progress_callback(checked, total)``, when given, is invoked
        periodically through the gate pass so callers can drive a real
        progress bar — ``total`` is known up front here, unlike during the
        traversal.
        """
        live_paths = self.get_image_files(
            image_paths_or_dir,
            progress_callback=progress_callback,
            apply_dimension_gate=False,
        )
        # Build map from casefolded posix key to the *original-case* Path.
        # The casefolded keys drive the set diff; the original Paths flow
        # back out so downstream filesystem operations see what the disk
        # actually holds.
        live_by_key: dict[str, Path] = {
            self._path_compare_key(p): p for p in live_paths
        }
        existing_by_key: dict[str, Path] = {
            self._path_compare_key(Path(p)): Path(p) for p in existing_filenames
        }

        new_keys = set(live_by_key) - set(existing_by_key)
        missing_keys = set(existing_by_key) - set(live_by_key)

        gate_active = self.min_image_dimension > 1 or self.min_image_bytes > 0
        rejects = self._load_scan_rejects() if gate_active else {}
        new_rejects: dict[str, tuple[int, float]] = {}
        new_image_paths: set[Path] = set()
        skipped_too_small = 0
        total_new = len(new_keys)
        for i, key in enumerate(new_keys, start=1):
            path = live_by_key[key]
            if not gate_active:
                new_image_paths.add(path)
                continue
            st = None
            try:
                st = path.stat()
            except OSError as e:
                logger.debug(f"Skipping unstattable image during scan: {path}: {e}")
            if st is None:
                skipped_too_small += 1
            elif rejects.get(key) == (st.st_size, st.st_mtime):
                # Rejected before and unchanged since — no need to re-probe.
                new_rejects[key] = rejects[key]
                skipped_too_small += 1
            elif self._passes_dimension_gate(path, st):
                new_image_paths.add(path)
            else:
                new_rejects[key] = (st.st_size, st.st_mtime)
                skipped_too_small += 1
            if check_progress_callback and (i % 100 == 0 or i == total_new):
                check_progress_callback(i, total_new)
        if skipped_too_small:
            logger.info(
                f"Skipped {skipped_too_small} new image(s) under "
                f"{self.min_image_dimension}px in either dimension."
            )
        # Rebuilding from this run's rejects self-prunes entries for files
        # that were deleted or changed; skip the write when nothing moved.
        if gate_active and new_rejects != rejects:
            self._save_scan_rejects(new_rejects)

        missing_image_paths = {existing_by_key[k] for k in missing_keys}

        return new_image_paths, missing_image_paths

    def _filter_missing_images(
        self,
        missing_image_paths: set[Path],
        existing_embeddings: np.ndarray,
        existing_filenames: np.ndarray,
        existing_modtimes: np.ndarray,
        existing_metadatas: np.ndarray,
        model_id: str = LEGACY_ENCODER_SPEC,
        embedding_dim: int | None = None,
    ) -> IndexResult:
        """Remove missing images from existing arrays."""
        resolved_dim = embedding_dim or (
            int(existing_embeddings.shape[1])
            if existing_embeddings.ndim == 2 and existing_embeddings.size
            else 512
        )
        if not missing_image_paths:
            return IndexResult(
                embeddings=existing_embeddings,
                filenames=existing_filenames,
                modification_times=existing_modtimes,
                metadata=existing_metadatas,
                bad_files=[],
                model_id=model_id,
                embedding_dim=resolved_dim,
            )

        logger.warning(
            f"Removing {len(missing_image_paths)} missing images from existing embeddings."
        )

        # Convert missing paths to strings for comparison
        missing_image_strings = {path.as_posix() for path in missing_image_paths}

        # Create mask for images that still exist (NOT in missing set)
        mask = np.array(
            [fname not in missing_image_strings for fname in existing_filenames]
        )

        # Debug output
        removed_count = len(existing_filenames) - np.sum(mask)
        logger.info(f"Filtered {removed_count} missing images from index")

        return IndexResult(
            embeddings=existing_embeddings[mask],
            filenames=existing_filenames[mask],
            modification_times=existing_modtimes[mask],
            metadata=existing_metadatas[mask],
            bad_files=[],
            model_id=model_id,
            embedding_dim=resolved_dim,
        )

    def _combine_index_results(
        self, existing_result: IndexResult, new_result: IndexResult
    ) -> IndexResult:
        """Combine existing and new IndexResults."""
        # Handle empty existing embeddings
        if existing_result.embeddings.size == 0:
            existing_embeddings = np.empty(
                (0, new_result.embeddings.shape[1]), dtype=new_result.embeddings.dtype
            )
        else:
            existing_embeddings = existing_result.embeddings

        return IndexResult(
            embeddings=np.vstack((existing_embeddings, new_result.embeddings)),
            filenames=np.concatenate((existing_result.filenames, new_result.filenames)),
            modification_times=np.concatenate(
                (existing_result.modification_times, new_result.modification_times)
            ),
            metadata=np.concatenate((existing_result.metadata, new_result.metadata)),
            bad_files=existing_result.bad_files + new_result.bad_files,
            model_id=new_result.model_id,
            embedding_dim=new_result.embedding_dim,
        )

    def create_index(
        self,
        image_paths_or_dir: list[Path] | Path,
        create_index: bool = True,
        batch_size: int = DEFAULT_BATCH_SIZE,
        num_workers: int = DEFAULT_NUM_WORKERS,
    ) -> IndexResult:
        """Index images using CLIP and save their embeddings."""
        reject_sink: dict[str, tuple[int, float]] = {}
        image_paths = self.get_image_files(image_paths_or_dir, reject_sink=reject_sink)
        self._save_scan_rejects(reject_sink)
        total_images = len(image_paths)
        progress_callback = tqdm_progress_callback(total_images)

        logger.info(f"Creating index {self.embeddings_path}...")
        self.embeddings_path.parent.mkdir(parents=True, exist_ok=True)
        result = self._process_images_batch(
            image_paths,
            progress_callback=progress_callback,
            batch_size=batch_size,
            num_workers=num_workers,
        )

        if create_index:
            self._save_embeddings(result)
            logger.info(
                f"Indexed {len(result.embeddings)} images and saved to {self.embeddings_path}"
            )
            result.umap_embeddings = self.create_umap_index(result.embeddings)
            logger.info(
                f"Created UMAP index with shape: {result.umap_embeddings.shape}"
            )

        self._touch_last_updated()
        return result

    async def create_index_async(
        self,
        image_paths_or_dir: list[Path] | Path,
        album_key: str,
        create_index: bool = True,
        batch_size: int = DEFAULT_BATCH_SIZE,
        num_workers: int = DEFAULT_NUM_WORKERS,
    ) -> IndexResult | None:
        """Asynchronously index images using CLIP with progress tracking."""
        logger.info("Starting asynchronous indexing operation")
        progress_tracker.start_operation(album_key, 0, "scanning")

        def traversal_callback(count, message):
            progress_tracker.update_total_images(album_key, max(count, 0))
            progress_tracker.update_progress(album_key, count, message)

        # Offload the blocking traversal to a thread, one album at a time
        # (see _scan_semaphore).
        scan_semaphore = _get_scan_semaphore()
        if scan_semaphore.locked():
            progress_tracker.update_progress(
                album_key, 0, "Waiting for another album's file scan to finish…"
            )
        reject_sink: dict[str, tuple[int, float]] = {}
        async with scan_semaphore:
            image_paths = await asyncio.to_thread(
                self.get_image_files,
                image_paths_or_dir,
                progress_callback=traversal_callback,
                reject_sink=reject_sink,
            )
        # Seed the reject cache so the first *update* doesn't have to
        # re-probe everything the gate just turned away.
        self._save_scan_rejects(reject_sink)
        total_images = len(image_paths)
        logger.info(
            f"Found {total_images} image files in {describe_image_source(image_paths_or_dir)}"
        )
        if total_images == 0:
            progress_tracker.set_error(
                album_key, "No image files found in album directory(ies)"
            )
            return

        progress_tracker.start_operation(album_key, total_images, "indexing")

        try:
            self.embeddings_path.parent.mkdir(parents=True, exist_ok=True)
            result = await self._process_images_batch_async(
                image_paths, album_key, batch_size=batch_size, num_workers=num_workers
            )
            progress_tracker.update_progress(
                album_key, total_images, "Saving index file"
            )
            if create_index:
                self._save_embeddings(result)
        except Exception as e:
            progress_tracker.set_error(album_key, str(e))
            raise

        progress_tracker.start_operation(album_key, total_images, "mapping")
        try:
            umap_embeddings = await asyncio.to_thread(
                self.create_umap_index, result.embeddings
            )
            result.umap_embeddings = umap_embeddings
            self._register_unreadable_files_warning(album_key, result)
            progress_tracker.complete_operation(
                album_key, "Indexing completed successfully"
            )
            self._touch_last_updated()
            return result
        except Exception as e:
            progress_tracker.set_error(album_key, str(e))
            raise

    def _load_existing_index_arrays(self) -> _ExistingIndex:
        """Read the saved ``.npz`` arrays and verify the stored encoder spec.

        Raises :class:`EmbeddingCacheMismatch` when the on-disk encoder model
        differs from this instance's ``encoder_spec`` — mixing them silently
        would produce nonsense similarity scores.
        """
        data = np.load(self.embeddings_path, allow_pickle=True)
        existing_embeddings = data["embeddings"]
        existing_filenames = data["filenames"]
        existing_modtimes = data["modification_times"]
        existing_metadatas = data["metadata"]
        existing_model_id = (
            str(data["model_id"]) if "model_id" in data.files else LEGACY_ENCODER_SPEC
        )
        existing_dim = (
            int(data["embedding_dim"])
            if "embedding_dim" in data.files
            else (int(existing_embeddings.shape[1]) if existing_embeddings.size else 512)
        )
        if existing_model_id != self.encoder_spec:
            raise EmbeddingCacheMismatch(
                existing_model_id, self.encoder_spec, str(self.embeddings_path)
            )
        return _ExistingIndex(
            embeddings=existing_embeddings,
            filenames=existing_filenames,
            modification_times=existing_modtimes,
            metadata=existing_metadatas,
            model_id=existing_model_id,
            embedding_dim=existing_dim,
        )

    def _finalize_index_update(
        self,
        filtered_existing: IndexResult,
        new_result: IndexResult,
        missing_image_count: int,
        *,
        on_save_start: Callable[[], None] | None = None,
    ) -> tuple[IndexResult, bool]:
        """Decide between save-the-combined-batch and noop, return the result.

        When there are no new files and no removed files this is a true noop:
        ``_save_embeddings`` is *not* called and the caller is expected to
        keep using the existing on-disk index. The second tuple element
        (``did_rebuild``) lets the caller know whether the UMAP should be
        treated as freshly invalidated.

        ``on_save_start`` (when supplied) fires immediately before the
        combine+save runs, so the async caller can flip its progress tracker
        to "Saving updated index" only when there's actually going to be a
        save — without the hook the noop path would briefly show a stale
        "Saving" message.

        ``umap_embeddings`` on the returned ``IndexResult`` is left ``None``
        because attaching UMAP differs by call path (sync vs async-thread).
        """
        new_files_indexed = new_result.embeddings.shape[0]
        old_files_removed = missing_image_count

        if new_files_indexed == 0 and old_files_removed == 0:
            return (
                IndexResult(
                    embeddings=filtered_existing.embeddings,
                    filenames=filtered_existing.filenames,
                    modification_times=filtered_existing.modification_times,
                    metadata=filtered_existing.metadata,
                    bad_files=new_result.bad_files,
                    model_id=filtered_existing.model_id,
                    embedding_dim=filtered_existing.embedding_dim,
                ),
                False,
            )

        if on_save_start is not None:
            on_save_start()
        combined = self._combine_index_results(filtered_existing, new_result)
        self._save_embeddings(combined)
        return combined, True

    def update_index(
        self,
        image_paths_or_dir: list[Path] | Path,
        batch_size: int = DEFAULT_BATCH_SIZE,
        num_workers: int = DEFAULT_NUM_WORKERS,
    ) -> IndexResult | None:
        """Update existing embeddings with new images."""
        if not self.embeddings_path.exists():
            raise FileNotFoundError(
                f"Embeddings file {self.embeddings_path} does not exist. "
                "Please create an index first."
            )

        try:
            existing = self._load_existing_index_arrays()

            logger.info(
                f"Scanning for new images in {describe_image_source(image_paths_or_dir)}..."
            )
            new_image_paths, missing_image_paths = self._get_new_and_missing_images(
                image_paths_or_dir,
                existing.filenames,
            )
            filtered_existing = self._filter_missing_images(
                missing_image_paths,
                existing.embeddings,
                existing.filenames,
                existing.modification_times,
                existing.metadata,
                model_id=existing.model_id,
                embedding_dim=existing.embedding_dim,
            )

            if len(filtered_existing.filenames) == 0 and len(new_image_paths) == 0:
                logger.warning(
                    "No images found in album directory(ies). Exiting update."
                )
                return None

            total_new_images = len(new_image_paths)
            logger.info(
                f"Found {total_new_images} new images to index, "
                f"{len(missing_image_paths)} missing. Beginning indexing..."
            )

            new_result = self._process_images_batch(
                list(new_image_paths), batch_size=batch_size, num_workers=num_workers
            )

            logger.info(
                f"New files indexed: {new_result.embeddings.shape[0]}, "
                f"Old files removed: {len(missing_image_paths)}"
            )

            result, did_rebuild = self._finalize_index_update(
                filtered_existing, new_result, len(missing_image_paths)
            )
            if not did_rebuild:
                logger.info(
                    "No new images needed to be indexed. Will not regenerate umap"
                )
            else:
                logger.info("Indexing completed successfully. Saving updated index...")

            # Attach UMAP: when ``did_rebuild`` is True the saved npz invalidates
            # the umap.npz cache and the property rebuilds; otherwise the property
            # just loads the existing UMAP from disk.
            result.umap_embeddings = self.umap_embeddings
            if did_rebuild and result.umap_embeddings is not None:
                logger.info(
                    f"UMAP index created with shape: {result.umap_embeddings.shape}"
                )

            self._touch_last_updated()
            return result

        except Exception as e:
            logger.error(f"Failed to update index: {e}")
            raise

    async def update_index_async(
        self,
        image_paths_or_dir: list[Path] | Path,
        album_key: str,
        batch_size: int = DEFAULT_BATCH_SIZE,
        num_workers: int = DEFAULT_NUM_WORKERS,
    ) -> IndexResult | None:
        """Asynchronously update existing embeddings with new images."""
        if not self.embeddings_path.exists():
            raise FileNotFoundError(
                f"Embeddings file {self.embeddings_path} does not exist. "
                "Please create an index first."
            )

        try:
            # Register before loading: reading a large existing .npz can take
            # seconds, and progress polls during it must not report "idle".
            progress_tracker.start_operation(album_key, 0, "scanning")
            progress_tracker.update_progress(album_key, 0, "Loading existing index...")

            existing = self._load_existing_index_arrays()

            def traversal_callback(count, message):
                # Update the total as we discover more files.
                progress_tracker.update_total_images(album_key, max(count, 0))
                progress_tracker.update_progress(album_key, count, message)

            def check_progress_callback(checked, total):
                # Unlike the open-ended traversal, the gate pass knows its
                # total up front, so it can drive a real percentage.
                progress_tracker.update_total_images(album_key, total)
                progress_tracker.update_progress(
                    album_key,
                    checked,
                    f"Checking new image files ({checked:,} of {total:,})...",
                )

            # One album traverses at a time (see _scan_semaphore).
            scan_semaphore = _get_scan_semaphore()
            if scan_semaphore.locked():
                progress_tracker.update_progress(
                    album_key, 0, "Waiting for another album's file scan to finish…"
                )
            async with scan_semaphore:
                new_image_paths, missing_image_paths = await asyncio.to_thread(
                    self._get_new_and_missing_images,
                    image_paths_or_dir,
                    existing.filenames,
                    progress_callback=traversal_callback,
                    check_progress_callback=check_progress_callback,
                )

            filtered_existing = self._filter_missing_images(
                missing_image_paths,
                existing.embeddings,
                existing.filenames,
                existing.modification_times,
                existing.metadata,
                model_id=existing.model_id,
                embedding_dim=existing.embedding_dim,
            )

            if len(filtered_existing.filenames) == 0 and len(new_image_paths) == 0:
                progress_tracker.set_error(
                    album_key, "No images found in album directory(ies)"
                )
                return None

            total_new_images = len(new_image_paths)
            progress_tracker.start_operation(album_key, total_new_images, "indexing")

            new_result = await self._process_images_batch_async(
                list(new_image_paths),
                album_key,
                batch_size=batch_size,
                num_workers=num_workers,
            )

            logger.info(
                f"New files indexed: {new_result.embeddings.shape[0]}, "
                f"Old files removed: {len(missing_image_paths)}"
            )

            # The save (when needed) is still a blocking np.savez, so push the
            # combine/save through ``to_thread`` to keep the event loop free.
            # The "Saving updated index" progress message only fires if a save
            # is actually going to happen — see ``on_save_start`` below.
            def _on_save_start() -> None:
                progress_tracker.update_progress(
                    album_key, total_new_images, "Saving updated index"
                )

            result, did_rebuild = await asyncio.to_thread(
                self._finalize_index_update,
                filtered_existing,
                new_result,
                len(missing_image_paths),
                on_save_start=_on_save_start,
            )
            # Before either completion path below: a run that indexed nothing
            # new can still have skipped files, and complete_operation is what
            # consumes the queue.
            self._register_unreadable_files_warning(album_key, result)

            if not did_rebuild:
                logger.info(
                    "No new images needed to be indexed. Will not regenerate umap"
                )
                progress_tracker.complete_operation(
                    album_key, "No new images needed to be indexed"
                )
            else:
                progress_tracker.start_operation(album_key, total_new_images, "mapping")

            # UMAP rebuild (when needed) is the slow step; keep it off-thread.
            result.umap_embeddings = await asyncio.to_thread(lambda: self.umap_embeddings)

            if did_rebuild:
                progress_tracker.complete_operation(
                    album_key,
                    f"Successfully indexed {len(result.embeddings)} new images",
                )

            self._touch_last_updated()
            return result

        except Exception as e:
            progress_tracker.set_error(album_key, str(e))
            raise

    def create_umap_index(self, embeddings: np.ndarray) -> np.ndarray:
        """
        Create a UMAP index for the embeddings.

        Args:
            embeddings (np.ndarray): The image embeddings to create UMAP index for.
        Returns:
            np.ndarray: The UMAP embeddings.
        """
        if embeddings.size == 0:
            logger.info("No embeddings provided for UMAP index creation.")
            return np.empty((0, 2))

        # hide warnings from UMAP about TBB version
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore")
            # TO DO: Allow these constants to be configurable.
            n_neighbors = min(15, len(embeddings) - 1) if len(embeddings) > 1 else 1
            umap_model = UMAP(
                n_neighbors=n_neighbors, n_components=2, min_dist=0.05, metric="cosine"
            )
            try:
                umap_embeddings = umap_model.fit_transform(embeddings)
            except Exception as e:
                logger.error(f"UMAP fitting failed: {e}")
                return np.empty((0, 2))

        cache_file = self.embeddings_path.parent / "umap.npz"
        umap_embeddings = np.asarray(umap_embeddings)
        atomic_savez(cache_file, umap=umap_embeddings)
        logger.info(f"UMAP embeddings shape: {umap_embeddings.shape}")
        return umap_embeddings

    @property
    def umap_embeddings(self) -> np.ndarray:
        """
        Load UMAP embeddings from disk, rebuilding the cache when it is stale.

        Rebuilds are serialized per index path. Callers reach this from worker
        threads (the semantic map fetches ``/umap_data`` and ``/cluster_labels``
        in parallel, and both resolve coordinates off the event loop), and the
        freshness check is a check-then-act on an mtime that is not written
        until the fit *finishes* — so without the lock both callers see the
        same stale cache and both fit.

        That is not merely wasteful. ``UMAP`` is constructed without a
        ``random_state``, so two fits of the same input produce *different*
        layouts; the two endpoints would then return cluster ids describing
        different coordinate sets, which is exactly the divergence the map's
        hover labels rely on not happening.

        Returns:
            np.ndarray: The UMAP embeddings.
        """
        cache_file = self.embeddings_path.parent / "umap.npz"
        if not self._umap_cache_is_stale(cache_file):
            return np.load(cache_file, allow_pickle=True)["umap"]

        with _umap_build_lock(cache_file):
            # Re-check under the lock: whoever held it before us has almost
            # certainly just written the cache we were about to rebuild.
            if not self._umap_cache_is_stale(cache_file):
                return np.load(cache_file, allow_pickle=True)["umap"]
            embeddings = self.open_cached_embeddings(self.embeddings_path)["embeddings"]
            logger.info(f"Creating UMAP index for {embeddings.shape[0]} embeddings")
            return self.create_umap_index(embeddings)

    def _umap_cache_is_stale(self, cache_file: Path) -> bool:
        """Whether ``umap.npz`` is missing or older than the index it describes."""
        return (
            not cache_file.exists()
            or cache_file.stat().st_mtime < self.embeddings_path.stat().st_mtime
        )

    @property
    def indexes(self) -> dict[str, np.ndarray]:
        """
        Load all indexes from the embeddings file.

        Blocking, and not always cheaply: on a cache miss this is a full
        ``np.load`` of the index — including unpickling the per-image
        metadata object array — plus copies and a sort. Async callers must
        use :meth:`load_indexes`.

        Returns:
            Dict[str, np.ndarray]: Dictionary containing all indexes.
        """
        data = self.open_cached_embeddings(self.embeddings_path)
        return data

    # Main search entry point.
    def search_images_by_text_and_image(
        self,
        query_image_data: Image.Image | None = None,
        positive_query: str | None = "",
        negative_query: str | None = None,
        image_weight: float = 0.5,
        positive_weight: float = 0.5,
        negative_weight: float = 0.5,
        top_k: int = 5,
        minimum_score: float | None = None,
        use_query_optimization: bool | None = None,
        media_filter: str = "both",
    ) -> tuple[list[int], list[float]]:
        """
        Search for images similar to a query image and a positive/negative text prompt, with separate weights.
        Any of the queries can be None; if so, their corresponding weight is set to zero and they are not used.
        Args:
            query_image_data (Image or None): PIL Image data for the query image.
            positive_query (str or None): Positive text prompt.
            negative_query (str or None): Negative text prompt.
            image_weight (float): Weight for image embedding.
            positive_weight (float): Weight for positive text embedding.
            negative_weight (float): Weight for negative text embedding (should be positive; will be subtracted).
            top_k (int): Number of top results.
            minimum_score (float or None): Minimum similarity score. None
                resolves the encoder's own default floor — the three backends
                do not share a score scale, so there is no one number that
                filters honestly for all of them.
            use_query_optimization (bool or None): Per-album SigLIP toggle. When
                set, controls prompt-template ensembling for SigLIP encoders.
                Ignored by other backends. ``None`` keeps the encoder's current
                setting (the module-level default, typically).
            media_filter (str): "images" or "videos" restricts the candidates
                to that media type *before* ``top_k`` is applied, so a
                filtered search still returns up to ``top_k`` results rather
                than whatever survives of an unfiltered top ``top_k``.
                Anything else means both.
        Returns:
            tuple: (indexes, similarities)
        """
        if minimum_score is None:
            minimum_score = default_min_search_score(self.encoder_spec)

        data = self.open_cached_embeddings(self.embeddings_path)
        embeddings = data["embeddings"]
        filenames = data["filenames"]
        filename_map = data["filename_map"]

        # Search uses a cached encoder so repeated queries don't reload the
        # model — especially important for SigLIP, which otherwise re-issues
        # HF Hub HEAD checks for every search.
        encoder = get_cached_encoder(self.encoder_spec, cache_dir=self._clip_root())
        device = encoder.device

        # Per-album SigLIP toggle for prompt ensembling. Other encoders ignore
        # the attribute entirely.
        if use_query_optimization is not None and hasattr(encoder, "use_ensembling"):
            encoder.use_ensembling = use_query_optimization

        # Pre-declare every GPU tensor and downstream numpy buffer the finally
        # block needs to release. The previous ``del locals()[name]`` loop was
        # a no-op — locals() returns a dict copy in functions, so the actual
        # local bindings (and the VRAM they pinned) lived on until the frame
        # itself was destroyed. Binding here lets the finally use plain ``del``
        # to drop the references *before* ``_cleanup_cuda_memory`` runs
        # ``torch.cuda.empty_cache()``, so the allocator can actually reclaim
        # the freed memory instead of leaving it pinned.
        image_embedding = None
        pos_emb = None
        neg_emb = None
        embeddings_tensor = None
        norm_embeddings = None
        cos_img = None
        cos_pos = None
        cos_neg = None
        positive_score_sum = None
        similarities = None

        try:
            self._check_cache_compatibility(data, encoder)

            # Drop weights for queries that aren't actually present.
            if query_image_data is None:
                image_weight = 0.0
            if not positive_query:
                positive_weight = 0.0
            if not negative_query:
                negative_weight = 0.0
            if image_weight == 0.0 and positive_weight == 0.0 and negative_weight == 0.0:
                return [], []

            # Encode only the inputs that will actually contribute.
            if image_weight > 0.0:
                pil_image = ImageOps.exif_transpose(query_image_data).convert("RGB")
                image_embedding = torch.from_numpy(
                    encoder.encode_images([pil_image])[0]
                ).to(device)
            if positive_weight > 0.0:
                pos_emb = torch.from_numpy(
                    encoder.encode_text([positive_query])[0]
                ).to(device)
            if negative_weight > 0.0:
                neg_emb = torch.from_numpy(
                    encoder.encode_text([negative_query])[0]
                ).to(device)

            # Stored embeddings produced by encoders.py are already unit-norm,
            # but legacy caches may not be, so we normalize defensively.
            embeddings_tensor = torch.tensor(embeddings, dtype=torch.float32, device=device)
            norm_embeddings = F.normalize(embeddings_tensor, dim=-1)

            # Score-space combine: compute per-modality cosines, calibrate the
            # text ones (no-op for CLIP/OpenCLIP, sigmoid for SigLIP), and
            # take a weighted average over the active positive contributions.
            # The negative contribution is subtracted from that average so the
            # negative weight acts as a penalty rather than diluting the
            # positive direction. This makes the slider semantics honest:
            # combining in embedding space (the previous approach) lets
            # image-image cosines silently dominate image-text ones because
            # the two live on different scales.
            n = norm_embeddings.shape[0]
            positive_score_sum = np.zeros(n, dtype=np.float32)
            positive_weight_sum = 0.0

            if image_embedding is not None:
                cos_img = (norm_embeddings @ image_embedding).cpu().numpy()
                positive_score_sum += image_weight * cos_img
                positive_weight_sum += image_weight

            if pos_emb is not None:
                cos_pos = encoder.calibrate_similarity(
                    (norm_embeddings @ pos_emb).cpu().numpy()
                )
                positive_score_sum += positive_weight * cos_pos
                positive_weight_sum += positive_weight

            if positive_weight_sum > 0.0:
                similarities = positive_score_sum / positive_weight_sum
            else:
                similarities = positive_score_sum

            if neg_emb is not None:
                cos_neg = encoder.calibrate_similarity(
                    (norm_embeddings @ neg_emb).cpu().numpy()
                )
                similarities = similarities - negative_weight * cos_neg

            # Hidden media types drop to -inf so they can never make the cut:
            # the minimum-score check below discards them even when fewer
            # than top_k candidates remain.
            media_mask = media_filter_mask(filenames, media_filter)
            if media_mask is not None:
                similarities = np.where(media_mask, similarities, -np.inf)

            top_indices = similarities.argsort()[-top_k:][::-1]
            top_indices = [i for i in top_indices if similarities[i] >= minimum_score]

            if not top_indices:
                return [], []

            # Translate from filename array indices to sorted filename top_indices
            result_indices = [int(filename_map[filenames[i]]) for i in top_indices]
            result_similarities = similarities[top_indices].tolist()

            return result_indices, result_similarities
        finally:
            # Drop any local tensors / arrays so VRAM doesn't accumulate
            # across queries. All ten names are unconditionally bound above
            # (initially to None), so plain ``del`` is safe — no NameError
            # paths to guard against. The encoder itself is cached and
            # intentionally NOT closed here.
            del image_embedding, pos_emb, neg_emb
            del embeddings_tensor, norm_embeddings
            del cos_img, cos_pos, cos_neg
            del positive_score_sum, similarities
            self._cleanup_cuda_memory(device)

    def find_duplicate_clusters(self, similarity_threshold=0.995):
        """
        Find clusters of similar images based on cosine similarity.
        Args:
            similarity_threshold (float): Threshold for considering images as similar.
        """
        data = np.load(self.embeddings_path, allow_pickle=True)
        embeddings = data["embeddings"]
        filenames = data["filenames"]

        # Videos are excluded from duplicate detection. Their embedding
        # describes one extracted frame, and opening frames are frequently a
        # black slate or a title card — two unrelated clips would then sit at
        # ~1.0 cosine and be reported as duplicates, which users act on by
        # deleting. Their frames can also legitimately duplicate a photo.
        keep = np.array([not is_video(Path(str(f))) for f in filenames], dtype=bool)
        if not keep.all():
            embeddings = embeddings[keep]
            filenames = filenames[keep]
        if len(embeddings) == 0:
            return

        # Normalize embeddings. ``_l2_normalize`` carries an epsilon guard so
        # an all-zero row can't produce NaN here.
        norm_embeddings = _l2_normalize(embeddings, axis=-1)
        if not isinstance(norm_embeddings, np.ndarray):
            raise TypeError(
                f"_l2_normalize returned {type(norm_embeddings).__name__}, "
                "expected np.ndarray"
            )

        # Use NearestNeighbors with cosine metric
        nn = NearestNeighbors(metric="cosine", algorithm="brute")
        nn.fit(norm_embeddings)
        radius = 1 - similarity_threshold
        distances, indices = nn.radius_neighbors(norm_embeddings, radius=radius)

        # Build the graph
        G = nx.Graph()
        for i, nbrs in enumerate(indices):
            for j in nbrs:
                if i < j:  # avoid self and duplicate edges
                    G.add_edge(filenames[i], filenames[j])

        # Find clusters (connected components)
        clusters = list(nx.connected_components(G))
        for idx, cluster in enumerate(clusters, 1):
            print(f"Cluster {idx}:")
            for fname in sorted(cluster):
                print(fname)
            print()

    def get_image_path(self, index: int) -> Path:
        """
        Get the image path for a given index in the embeddings file.
        Args:
            index (int): Index of the image to retrieve.
        Returns: Path to the image file.
        """
        data = self.open_cached_embeddings(self.embeddings_path)
        sorted_filenames = data["sorted_filenames"]
        if index < 0 or index >= len(sorted_filenames):
            raise IndexError(f"Index {index} out of bounds for embeddings file.")
        return Path(sorted_filenames[index])

    def retrieve_image(
        self,
        index: int = 0,
    ) -> SlideSummary:
        """
        Retrieve the next image in the sequence or a random image if requested.
        Args:
            index (int): Index of the image to retrieve.
            Returns:
                SlideSummary: Path and description of the requested image.
        """
        data = self.open_cached_embeddings(self.embeddings_path)
        sorted_filenames = data["sorted_filenames"]
        sorted_metadata = data["sorted_metadata"]
        if index < 0 or index >= len(sorted_filenames):
            raise IndexError(f"Index {index} out of bounds for embeddings file.")

        return format_metadata(
            Path(sorted_filenames[index]),
            sorted_metadata[index],
            index,
            len(sorted_filenames),
        )

    async def load_indexes(self) -> dict[str, np.ndarray]:
        """:attr:`indexes` off the event loop.

        The cache behind it holds three entries, so any request touching a
        fourth album — or the first request after an index is rewritten —
        pays the full load. Measured at 0.34s for a 50,000-image index with
        modest metadata, page cache warm; a large library with real
        generation metadata and a cold cache is several times that, and the
        whole server is stopped for the duration.
        """
        return await asyncio.to_thread(lambda: self.indexes)

    async def load_cached_embeddings(self) -> dict[str, Any]:
        """:meth:`open_cached_embeddings` for this index, off the event loop."""
        return await asyncio.to_thread(
            self.open_cached_embeddings, self.embeddings_path
        )

    def remove_image_from_embeddings(self, index: int) -> None:
        """
        Remove an image from the embeddings file.
        """
        self.remove_images_from_embeddings([index])

    def remove_images_from_embeddings(self, indices: list[int]) -> None:
        """
        Remove a batch of images from the embeddings file in one rewrite.

        Args:
            indices: Sorted-order indices (the ones the API exposes) of the
                images to remove. All indices refer to the sort order BEFORE
                any removal — callers must not pre-shift them.

        The whole batch costs one .npz load and one atomic rewrite, instead
        of one full load/rewrite per image as repeated single deletions do.
        """
        if not indices:
            return
        try:
            # 1. Load data explicitly without using the cache wrapper
            # This ensures we get a fresh copy to work on
            with np.load(self.embeddings_path, allow_pickle=True) as data:
                filenames = data["filenames"].copy()
                embeddings = data["embeddings"].copy()
                modtimes = data["modification_times"].copy()
                metadata = data["metadata"].copy()
                extras = _copy_non_per_image_keys(data)
                # Reconstruct sorting locally to find correct indices. Must
                # match the (modtime, filename) lexsort used in
                # ``_open_npz_file`` or we'd find the wrong files to delete.
                sorted_indices = np.lexsort((filenames, modtimes))

            # 2. Map sorted-order indices to positions in the raw arrays.
            # All lookups happen against the same snapshot, so the batch
            # needs no reverse-order index-shifting dance.
            for index in indices:
                if index < 0 or index >= len(sorted_indices):
                    raise IndexError(f"Index {index} out of bounds for embeddings file.")
            original_indices = sorted_indices[np.asarray(indices, dtype=np.intp)]

            # 3. Remove from all arrays in one pass
            filenames = np.delete(filenames, original_indices)
            embeddings = np.delete(embeddings, original_indices, axis=0)
            modtimes = np.delete(modtimes, original_indices)
            metadata = np.delete(metadata, original_indices)

            # 4. Clear Cache immediately (Before touching disk)
            _open_npz_file.cache_clear()

            # 5. Atomically replace the on-disk index. The previous version
            # unlinked first and then wrote, which lost the entire index if
            # the subsequent write failed; ``atomic_savez`` writes to a
            # ``.tmp`` and renames into place instead.
            atomic_savez(
                self.embeddings_path,
                embeddings=embeddings,
                filenames=filenames,
                modification_times=modtimes,
                metadata=metadata,
                **extras,
            )

            # 6. Clear once more, then re-prime to verify the write.
            #
            # The second clear is the load-bearing one, and it has to come
            # *after* the rename: a reader that missed the cache before step 4
            # is holding the pre-delete snapshot, and bumping the generation
            # here is what stops it from caching that snapshot whenever it
            # happens to finish. Readers run in worker threads now, so that
            # interleaving is reachable; without this the index goes on
            # serving images that are no longer in it.
            #
            # Clearing alone is not enough, which is why _NpzIndexCache tracks
            # generations rather than just emptying a dict: the stale reader
            # can finish *during* the re-prime below, and a plain cache would
            # take its value and discard the fresh one.
            _open_npz_file.cache_clear()
            _open_npz_file(self.embeddings_path)

        except Exception as e:
            logger.error(f"Error removing images: {e}")
            raise

    def update_image_path(self, index: int, new_path: Path) -> None:
        """
        Update the path of an image in the embeddings file after it has been moved.

        Args:
            index: The sorted index of the image in the embeddings
            new_path: The new path to the image file
        """
        try:
            # Load fresh copies of the raw arrays. We must NOT operate on the
            # `_open_npz_file` cache here — concurrent readers share that dict,
            # and mutating ``filenames`` in place would expose a half-edited
            # array to anyone reading mid-update.
            with np.load(self.embeddings_path, allow_pickle=True) as data:
                filenames = data["filenames"].copy()
                embeddings = data["embeddings"].copy()
                modtimes = data["modification_times"].copy()
                metadata = data["metadata"].copy()
                extras = _copy_non_per_image_keys(data)
                # Match the (modtime, filename) lexsort used elsewhere — see
                # ``_open_npz_file`` for the rationale.
                sorted_indices = np.lexsort((filenames, modtimes))
                sorted_filenames = filenames[sorted_indices]

            current_filename = sorted_filenames[index]

            # Find the index in the original (unsorted) arrays
            original_idx = np.where(filenames == current_filename)[0][0]

            # Convert new_path to string
            new_path_str = str(new_path)

            # Check if the new path is longer than the current dtype allows
            current_dtype = filenames.dtype
            if hasattr(current_dtype, "itemsize"):
                # For string dtypes, check if we need to resize
                max_len = current_dtype.itemsize // 4  # Unicode chars are 4 bytes each
                if len(new_path_str) > max_len:
                    # Need to create a new array with larger dtype
                    new_max_len = max(len(new_path_str), max_len) + 50  # Add buffer
                    filenames = filenames.astype(f"<U{new_max_len}")

            # Update the filename in the now-private copy
            filenames[original_idx] = new_path_str

            # Invalidate the shared cache BEFORE the write so any concurrent
            # reader gets the on-disk version (old or new) rather than a stale
            # cached object whose backing arrays we just rewrote.
            _open_npz_file.cache_clear()

            # Save updated data atomically so a partial write never leaves
            # the index unloadable.
            atomic_savez(
                self.embeddings_path,
                embeddings=embeddings,
                filenames=filenames,
                modification_times=modtimes,
                metadata=metadata,
                **extras,
            )

            logger.info(f"Updated path in embeddings: {current_filename} -> {new_path}")
        except Exception as e:
            logger.error(f"Failed to update image path in embeddings: {e}")
            raise

        # Re-clear after the write. As in remove_images_from_embeddings, this
        # is what disqualifies a reader still loading the pre-update file --
        # it bumps the cache generation, so that reader's result is dropped
        # rather than cached, whenever it lands.
        _open_npz_file.cache_clear()

    # This is not used in the current implementation, but can be useful for testing.
    def iterate_images(
        self, random: bool = False
    ) -> Generator[SlideSummary, None, None]:
        """
        Iterate over images in the embeddings file.
        Yields:
            SlideSummary: Summary for each image.
        """
        # Use cached version instead of direct np.load
        data = self.open_cached_embeddings(self.embeddings_path)
        filenames = data["filenames"]
        metadata = data["metadata"]

        if random:
            indices = np.random.permutation(len(filenames))
        else:
            indices = np.arange(len(filenames))
        for idx in indices:
            image_path = Path(filenames[idx])
            yield format_metadata(image_path, metadata[idx], int(idx), len(filenames))

    @staticmethod
    def open_cached_embeddings(embeddings_path: Path) -> dict[str, Any]:
        """
        Static wrapper calling the global function.
        Works for both Embeddings.open_cached_embeddings() and self.open_cached_embeddings().
        """
        return _open_npz_file(embeddings_path)

    @staticmethod
    def extract_image_metadata(pil_image: Image.Image) -> dict:
        """Extract metadata from an image using the dedicated extractor."""
        return MetadataExtractor.extract_image_metadata(pil_image)

    @staticmethod
    def extract_video_metadata(video_path: Path) -> dict:
        """Extract a video's embedded generation record, if it has one."""
        return MetadataExtractor.extract_video_metadata(video_path)


def tqdm_progress_callback(total_images):
    """Returns a callback function for tqdm progress reporting."""
    pbar = tqdm(total=total_images, desc="Indexing images", unit="img")

    def callback(count, total_images, message):
        pbar.n = count
        pbar.set_description(message)
        pbar.refresh()
        if count >= total_images:
            pbar.close()

    return callback


def print_cuda_message():
    """Print a message about CUDA availability."""
    if os.environ.get("PHOTOMAP_CUDA_GRIPE"):
        return
    if torch.cuda.is_available():
        # ROCm builds of PyTorch drive AMD GPUs through the torch.cuda API, so
        # is_available() is True there too; torch.version.hip tells them apart.
        if getattr(torch.version, "hip", None):
            logger.info("ROCm (AMD GPU) detected. Using GPU acceleration for indexing.")
        else:
            logger.info("CUDA detected. Using GPU acceleration for indexing.")
    else:
        logger.info("CUDA not detected. Using CPU for indexing.")
    os.environ["PHOTOMAP_CUDA_GRIPE"] = "true"


print_cuda_message()
