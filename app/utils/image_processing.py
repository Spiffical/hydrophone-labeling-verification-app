import base64
from datetime import datetime
from functools import lru_cache
import hashlib
from io import BytesIO
import json
import logging
import math
import os
import re
import threading
import warnings
from typing import Any, Callable, Dict, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
from matplotlib.backends.backend_agg import FigureCanvasAgg
import matplotlib.colors as mcolors
from matplotlib.figure import Figure
import numpy as np
import plotly.graph_objects as go
import scipy
import scipy.io as sio
import scipy.signal as scipy_signal
import soundfile as sf
from cachetools import LRUCache
from concurrent.futures import ThreadPoolExecutor
import PIL
from PIL import Image
try:
    import torch
except Exception:  # pragma: no cover - defensive fallback for broken installs
    torch = None

from app.utils.background_render import (
    PRIORITY_THIS_PAGE,
    background_renderer,
)
from app.utils.colmap_hyd import colmap_hyd_py
from app.utils.png_encoding import encode_colormapped_png, shrink_png
from app.utils.render_disk_cache import RenderDiskCache, render_key_digest
from app.services.modal_boxes import MODAL_PAGE_TOLERANCE, modal_page_windows
from app.defaults import DEFAULT_CACHE_MAX_SIZE, DEFAULT_CACHE_MEMORY_MB, DEFAULT_MODAL_PAGE_SECONDS
from app.services.spectrogram_presets import (
    get_item_spectrogram_recommendation,
    get_spectrogram_presets,
)

logger = logging.getLogger(__name__)

_MB = 1024 * 1024
# Entries a cache keeps however large they are: the clip on screen and the ones
# either side of it.
_CACHE_MIN_ENTRIES = 4


def _cached_size(value: Any) -> int:
    if isinstance(value, (bytes, str)):
        return len(value)
    if isinstance(value, dict):
        return sum(
            entry.nbytes
            for name, entry in value.items()
            if isinstance(entry, np.ndarray) and not (name == "psd" and value.get("_header_only"))
        )
    return 0


class _BoundedCache(LRUCache):
    """An LRU cache limited by its number of entries and by the memory they
    hold: a minute-long clip generated from audio can take 200 MB, a short one 2."""

    def __init__(self, maxsize: int, max_bytes: int):
        super().__init__(maxsize)
        self.max_bytes = int(max_bytes)
        self.bytes = 0
        self._sizes: Dict[Any, int] = {}

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.bytes += (size := _cached_size(value)) - self._sizes.get(key, 0)
        self._sizes[key] = size
        self.shrink_to_fit()

    def __delitem__(self, key):
        super().__delitem__(key)
        self.bytes -= self._sizes.pop(key, 0)

    def clear(self):
        super().clear()
        self._sizes.clear()
        self.bytes = 0

    def shrink_to_fit(self):
        while self.bytes > self.max_bytes and len(self) > _CACHE_MIN_ENTRIES:
            self.popitem()


spectrogram_cache = _BoundedCache(DEFAULT_CACHE_MAX_SIZE, DEFAULT_CACHE_MEMORY_MB * _MB * 3 // 4)
audio_spectrogram_cache = _BoundedCache(DEFAULT_CACHE_MAX_SIZE, DEFAULT_CACHE_MEMORY_MB * _MB * 3 // 4)
# PNG bytes.
image_cache = _BoundedCache(DEFAULT_CACHE_MAX_SIZE * 2, DEFAULT_CACHE_MEMORY_MB * _MB // 4)
# Spectrograms without their levels (axes, size, contrast): all that is needed
# to lay out a clip whose picture is already drawn.
spectrogram_header_cache = _BoundedCache(2048, 64 * _MB)
_render_disk_cache = RenderDiskCache(None, 0)

SPECTROGRAM_SOURCE_EXISTING = "existing"
SPECTROGRAM_SOURCE_AUDIO_GENERATED = "audio_generated"
SPECTROGRAM_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
SPECTROGRAM_FILENAME_TIME_RANGE_RE = re.compile(
    r"(?P<start>\d{8}T\d{6}(?:\.\d+)?Z)_(?P<end>\d{8}T\d{6}(?:\.\d+)?Z)"
)
MODAL_TRANSPORT_FLOAT64 = "float64"
MODAL_TRANSPORT_FLOAT32 = "float32"
MODAL_TRANSPORT_UINT16 = "uint16"
MODAL_RASTER_TILE_MAX_DIMENSION = 4096
MODAL_RASTER_TILE_OVERLAP_CELLS = 128
# Grid card spectrograms: 1.5 x 1.5 inches at 72 dpi (108 x 108 pixels).
GRID_IMAGE_INCHES = 1.5
GRID_IMAGE_DPI = 72
# Long clips open a page at a time (display.modal_page_seconds); reviewers can
# also pick a closer page, and the modal image is tiled finely enough for it.
MODAL_PAGE_SECONDS_CLOSE = 120.0
DEFAULT_SPECTROGRAM_RENDER_SETTINGS: Dict[str, Any] = {
    "source": SPECTROGRAM_SOURCE_EXISTING,
    "win_dur_s": 1.0,
    "overlap": 0.5,
    "freq_min_hz": 5.0,
    "freq_max_hz": 100.0,
}
_TORCH_MISSING_WARNED = False
_AUDIO_FALLBACK_WARNED = set()
# Frequency rows' levels are found several rows at a time on large spectrograms.
_ROW_WORKERS = max(1, min(4, os.cpu_count() or 1))
_ROW_EXECUTOR = ThreadPoolExecutor(max_workers=_ROW_WORKERS, thread_name_prefix="spectrogram-rows")
_PARALLEL_ROWS_MIN_CELLS = 2_000_000
_AUDIO_SPECTROGRAM_CACHE_LOCK = threading.Lock()
_SPECTROGRAM_CACHE_LOCK = threading.Lock()
_IMAGE_CACHE_LOCK = threading.Lock()
_HEADER_CACHE_LOCK = threading.Lock()
_MATPLOTLIB_RENDER_LOCK = threading.Lock()
_AUDIO_SPECTROGRAM_INFLIGHT = {}
_SPECTROGRAM_INFLIGHT = {}
_IMAGE_INFLIGHT = {}
_HEADER_INFLIGHT = {}


def _bounded_modal_pixel_dimension(value: Any) -> Optional[int]:
    try:
        parsed = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return max(1, min(MODAL_RASTER_TILE_MAX_DIMENSION, parsed))


def fit_modal_matrix_to_pixel_bounds(
    matrix: np.ndarray,
    *,
    max_width: Any = None,
    max_height: Any = None,
) -> np.ndarray:
    """Downsample a display raster without ever upscaling source data.

    How cells are combined follows config display.shrink (set_display_processing):
    averaged (Lanczos) by default, or each pixel's loudest cell ("peak")."""
    source = np.asarray(matrix)
    if source.ndim != 2 or source.size == 0:
        return source
    rows, columns = source.shape
    requested_width = _bounded_modal_pixel_dimension(max_width)
    requested_height = _bounded_modal_pixel_dimension(max_height)
    target_columns = min(columns, requested_width or columns)
    target_rows = min(rows, requested_height or rows)
    if (target_rows, target_columns) == (rows, columns):
        return source
    if _DISPLAY_PROCESSING["shrink"] == "peak":
        return _shrink_to_peaks(source, target_rows, target_columns)

    float_image = Image.fromarray(np.ascontiguousarray(source, dtype=np.float32))
    resized = float_image.resize(
        (target_columns, target_rows),
        resample=Image.Resampling.LANCZOS,
    )
    return np.asarray(resized, dtype=source.dtype)


def _exact_median(values: np.ndarray) -> float:
    """``np.median`` of a large 1-D float array, several times faster.

    A sample shows roughly where the middle is; counting the values below that
    neighbourhood and sorting only the ones inside it gives the exact middle
    value(s), and np.median itself takes the last step."""
    count = values.size
    if count < _PARALLEL_ROWS_MIN_CELLS:
        return float(np.median(values))
    sample = np.sort(values[:: count // 20_000])
    middle = sample.size // 2
    margin = max(200, sample.size // 40)
    lower, upper = sample[max(0, middle - margin)], sample[min(sample.size - 1, middle + margin)]
    first = (count - 1) // 2 - int(np.count_nonzero(values < lower))
    last = first + (count // 2 - (count - 1) // 2)
    near = values[(values >= lower) & (values <= upper)]
    if first < 0 or last >= near.size:
        return float(np.median(values))
    near.partition((first, last))
    return float(np.median(near[first:last + 1]))


def _row_percentiles(matrix: np.ndarray, percentile: float) -> np.ndarray:
    """``np.percentile(matrix, percentile, axis=1)``; rows are independent, so
    a large spectrogram's are shared out between threads."""
    rows = matrix.shape[0]
    if matrix.size < _PARALLEL_ROWS_MIN_CELLS or _ROW_WORKERS == 1 or rows < _ROW_WORKERS:
        return np.percentile(matrix, percentile, axis=1)
    edges = np.linspace(0, rows, _ROW_WORKERS + 1).astype(int)
    return np.concatenate(list(_ROW_EXECUTOR.map(
        lambda index: np.percentile(matrix[edges[index]:edges[index + 1]], percentile, axis=1),
        range(_ROW_WORKERS),
    )))


def _heard_levels(matrix: np.ndarray, axis: Optional[int], percentile: float = 50.0) -> np.ndarray:
    """A percentile (the median by default) of the cells above digital silence,
    per row (axis=1) or over the whole matrix (axis=None); 0 where every cell
    is silent."""
    if matrix.size and matrix.min() > _SILENT_DB:
        levels = (
            _row_percentiles(matrix, percentile)
            if axis == 1 and matrix.ndim == 2
            else np.percentile(matrix, percentile, axis=axis)
        )
    else:
        heard = matrix > _SILENT_DB
        masked = np.where(heard, matrix, np.nan)
        with np.errstate(all="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # all-silent rows
            levels = np.nanpercentile(masked, percentile, axis=axis)
    return np.nan_to_num(np.asarray(levels, dtype=np.float64), nan=0.0)


def _shrink_to_peaks(source: np.ndarray, target_rows: int, target_columns: int) -> np.ndarray:
    """Shrink a dB raster by keeping each pixel's loudest cell.

    Averaging spreads a click lasting one frame over the whole pixel, so short
    sounds fade as more frames share a pixel (a 20 s clip on a screen packs
    about 10 frames into each); the loudest cell keeps them. The loudest of
    several noise cells is also louder than a typical one, so the shrunk
    background is moved back to the level it had: row by row when frequencies
    are equalized (set_display_processing), otherwise over the whole raster,
    so the colour scale chosen from the full spectrogram still fits."""
    shrunk = np.asarray(source, dtype=np.float32)
    for axis, target in ((1, target_columns), (0, target_rows)):
        size = shrunk.shape[axis]
        if target < size:
            # Pixel i covers cells [i * size // target, (i + 1) * size // target).
            starts = (np.arange(target, dtype=np.int64) * size) // target
            shrunk = np.maximum.reduceat(shrunk, starts, axis=axis)
    per_row = _DISPLAY_PROCESSING["equalize_frequencies"] and shrunk.shape[0] == source.shape[0]
    axis = 1 if per_row else None
    lift = _heard_levels(shrunk, axis) - _heard_levels(np.asarray(source, dtype=np.float32), axis)
    if per_row:
        lift = lift[:, np.newaxis]
    shrunk = np.where(shrunk > _SILENT_DB, shrunk - lift, shrunk)
    return np.asarray(shrunk, dtype=source.dtype)


def _get_or_compute_cached(
    cache: LRUCache,
    key: Any,
    lock: threading.Lock,
    inflight: Dict[Any, threading.Event],
    compute: Callable[[], Any],
) -> Any:
    while True:
        with lock:
            if key in cache:
                return cache[key]
            event = inflight.get(key)
            if event is None:
                event = threading.Event()
                inflight[key] = event
                break
        with background_renderer.foreground():
            event.wait()

    try:
        with background_renderer.foreground():
            result = compute()
    except BaseException:
        with lock:
            if inflight.get(key) is event:
                inflight.pop(key, None)
            event.set()
        raise

    with lock:
        cache[key] = result
        if inflight.get(key) is event:
            inflight.pop(key, None)
        event.set()
    return result


def _cache_contains(cache: LRUCache, key: Any, lock: threading.Lock) -> bool:
    with lock:
        return key in cache


def _resize_cache(cache: LRUCache, maxsize: int) -> None:
    cache.clear()
    if hasattr(cache, "_Cache__maxsize"):
        cache._Cache__maxsize = maxsize
        return
    if hasattr(cache, "_LRUCache__maxsize"):
        cache._LRUCache__maxsize = maxsize
        return
    try:
        cache.maxsize = maxsize
    except AttributeError:
        pass


def set_render_cache_options(settings: Optional[Dict[str, Any]]) -> None:
    """Apply config ``cache.max_memory_mb``, ``render_cache_mb`` and
    ``render_cache_dir``. Without a folder and size nothing is kept on disk."""
    global _render_disk_cache
    settings = settings if isinstance(settings, dict) else {}
    memory = int(_coerce_float(
        settings.get("max_memory_mb"), DEFAULT_CACHE_MEMORY_MB, minimum=64, maximum=1024 * 1024
    )) * _MB
    for cache, lock, max_bytes in (
        (spectrogram_cache, _SPECTROGRAM_CACHE_LOCK, memory * 3 // 4),
        (audio_spectrogram_cache, _AUDIO_SPECTROGRAM_CACHE_LOCK, memory * 3 // 4),
        (image_cache, _IMAGE_CACHE_LOCK, memory // 4),
    ):
        with lock:
            cache.max_bytes = max_bytes
            cache.shrink_to_fit()
    _render_disk_cache = RenderDiskCache(
        settings.get("render_cache_dir"),
        int(_coerce_float(settings.get("render_cache_mb"), 0, minimum=0)) * _MB,
    )


@lru_cache(maxsize=1)
def _renderer_version() -> str:
    """Changes with the code and libraries that draw spectrograms, so pictures
    kept on disk or in browsers from an earlier version are never shown."""
    digest = hashlib.sha256()
    folder = os.path.dirname(os.path.abspath(__file__))
    for name in ("image_processing.py", "png_encoding.py", "colmap_hyd.py"):
        try:
            with open(os.path.join(folder, name), "rb") as handle:
                digest.update(handle.read())
        except OSError:
            digest.update(name.encode())
    versions = (np.__version__, matplotlib.__version__, PIL.__version__, scipy.__version__,
                sf.__version__, getattr(torch, "__version__", "none"))
    digest.update(repr([str(version) for version in versions]).encode())
    return digest.hexdigest()[:16]


def render_settings_version() -> str:
    """Names everything but the request that decides how a spectrogram looks."""
    return render_key_digest(
        _renderer_version(), sorted(_AUTO_CONTRAST.items()), sorted(_DISPLAY_PROCESSING.items())
    )[:12]


def _render_digest(kind: str, key: Any) -> str:
    return render_key_digest(kind, render_settings_version(), key)


def set_cache_sizes(maxsize: int) -> None:
    try:
        maxsize = int(maxsize)
    except (TypeError, ValueError):
        maxsize = DEFAULT_CACHE_MAX_SIZE
    maxsize = max(1, maxsize)
    with _SPECTROGRAM_CACHE_LOCK:
        _resize_cache(spectrogram_cache, maxsize)
    with _AUDIO_SPECTROGRAM_CACHE_LOCK:
        _resize_cache(audio_spectrogram_cache, maxsize)
    with _IMAGE_CACHE_LOCK:
        _resize_cache(image_cache, maxsize * 2)


def _coerce_float(value: Any, fallback: float, *, minimum: Optional[float] = None, maximum: Optional[float] = None) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = float(fallback)
    if minimum is not None:
        value = max(float(minimum), value)
    if maximum is not None:
        value = min(float(maximum), value)
    return float(value)


def _normalize_modal_transport_mode(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {
        MODAL_TRANSPORT_FLOAT64,
        MODAL_TRANSPORT_FLOAT32,
        MODAL_TRANSPORT_UINT16,
    }:
        return normalized
    if normalized in {"f32", "heatmap-f32", "heatmap_float32"}:
        return MODAL_TRANSPORT_FLOAT32
    if normalized in {"f64", "heatmap-f64", "heatmap_float64"}:
        return MODAL_TRANSPORT_FLOAT64
    if normalized in {"u16", "heatmap-u16", "heatmap_uint16"}:
        return MODAL_TRANSPORT_UINT16
    return MODAL_TRANSPORT_FLOAT32


def get_modal_transport_mode(cfg: Optional[Dict[str, Any]]) -> str:
    display_cfg = (cfg or {}).get("display", {})
    if not isinstance(display_cfg, dict):
        display_cfg = {}
    configured = display_cfg.get("modal_transport")
    if configured:
        return _normalize_modal_transport_mode(configured)
    return _normalize_modal_transport_mode(
        os.getenv("HYDRO_MODAL_TRANSPORT_MODE", MODAL_TRANSPORT_FLOAT32)
    )


def is_modal_prefetch_enabled(cfg: Optional[Dict[str, Any]]) -> bool:
    cache_cfg = (cfg or {}).get("cache", {})
    if not isinstance(cache_cfg, dict):
        cache_cfg = {}
    configured = cache_cfg.get("modal_prefetch_enabled")
    if configured is None and "prefetch_enabled" in cache_cfg:
        configured = cache_cfg.get("prefetch_enabled")
    if configured is None:
        return True
    return str(configured).strip().lower() not in {"0", "false", "no", "off"}


def get_modal_page_seconds(cfg: Optional[Dict[str, Any]]) -> Optional[float]:
    """Seconds of a long clip the modal shows at once; None shows whole clips."""
    display_cfg = (cfg or {}).get("display") if isinstance(cfg, dict) else None
    if not isinstance(display_cfg, dict):
        display_cfg = {}
    value = display_cfg.get("modal_page_seconds", DEFAULT_MODAL_PAGE_SECONDS)
    if value is None or value is False:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return DEFAULT_MODAL_PAGE_SECONDS
    return seconds if seconds > 0 else None


def modal_page_seconds_options(page_seconds: Optional[float]) -> list:
    """Page lengths a reviewer can pick: the dashboard's, plus a closer view."""
    if not page_seconds:
        return []
    options = {float(page_seconds)}
    if page_seconds > MODAL_PAGE_SECONDS_CLOSE:
        options.add(MODAL_PAGE_SECONDS_CLOSE)
    return sorted(options, reverse=True)


def modal_tile_seconds(cfg: Optional[Dict[str, Any]]) -> Optional[float]:
    """Seconds of a long clip each of its modal images covers; None for one image."""
    options = modal_page_seconds_options(get_modal_page_seconds(cfg))
    return min(options) if options else None


def get_spectrogram_render_settings(cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    base = dict(DEFAULT_SPECTROGRAM_RENDER_SETTINGS)
    section = (cfg or {}).get("spectrogram_render", {})
    if not isinstance(section, dict):
        section = {}

    source = str(section.get("source", base["source"])).strip().lower()
    if source not in {SPECTROGRAM_SOURCE_EXISTING, SPECTROGRAM_SOURCE_AUDIO_GENERATED}:
        source = base["source"]

    win_dur_s = _coerce_float(section.get("win_dur_s"), base["win_dur_s"], minimum=0.001, maximum=30.0)
    overlap = _coerce_float(section.get("overlap"), base["overlap"], minimum=0.0, maximum=0.99)
    freq_min_hz = _coerce_float(section.get("freq_min_hz"), base["freq_min_hz"], minimum=0.0, maximum=200000.0)
    freq_max_hz = _coerce_float(section.get("freq_max_hz"), base["freq_max_hz"], minimum=0.01, maximum=200000.0)
    if freq_max_hz <= freq_min_hz:
        freq_max_hz = max(freq_min_hz + 1.0, float(base["freq_max_hz"]))

    return {
        "source": source,
        "win_dur_s": win_dur_s,
        "overlap": overlap,
        "freq_min_hz": freq_min_hz,
        "freq_max_hz": freq_max_hz,
    }


def get_item_spectrogram_render_settings(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Resolve an item-scoped preset without mutating application config."""
    settings = get_spectrogram_render_settings(cfg)
    render_cfg = (cfg or {}).get("spectrogram_render", {})
    if not isinstance(render_cfg, dict) or not isinstance(item, dict):
        return settings

    active_preset_id = str(render_cfg.get("active_preset") or "").strip()
    active_preset = next(
        (
            preset
            for preset in get_spectrogram_presets(cfg)
            if preset["id"] == active_preset_id
        ),
        None,
    )
    if active_preset is None:
        return settings

    settings["active_preset"] = active_preset_id
    if active_preset.get("scope") != "item":
        return settings

    recommendation = get_item_spectrogram_recommendation(item, active_preset)
    settings["item_override_applied"] = recommendation is not None
    if recommendation:
        settings.update(recommendation)
    return settings


def _optional_float(value: Any) -> Optional[float]:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _display_limit_cache_token(value: Any) -> Optional[float]:
    parsed = _optional_float(value)
    if parsed is None or not np.isfinite(parsed):
        return None
    return round(float(parsed), 6)


def get_effective_item_spectrogram_render_settings(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    custom_freq_min_hz: Any = None,
    custom_freq_max_hz: Any = None,
) -> Dict[str, Any]:
    """Resolve presets first, then let explicit custom frequency limits win."""
    settings = get_item_spectrogram_render_settings(item, cfg)
    custom_min = _optional_float(custom_freq_min_hz)
    custom_max = _optional_float(custom_freq_max_hz)
    if custom_min is not None and (not np.isfinite(custom_min) or custom_min < 0.0):
        custom_min = None
    if custom_max is not None and (not np.isfinite(custom_max) or custom_max <= 0.0):
        custom_max = None

    candidate_min = custom_min if custom_min is not None else float(settings["freq_min_hz"])
    candidate_max = custom_max if custom_max is not None else float(settings["freq_max_hz"])
    custom_applied = (custom_min is not None or custom_max is not None) and candidate_max > candidate_min
    if custom_applied:
        settings["freq_min_hz"] = candidate_min
        settings["freq_max_hz"] = candidate_max
    settings["custom_frequency_override_applied"] = custom_applied
    return settings


def resolve_item_display_frequency_limits(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    custom_freq_min_hz: Any = None,
    custom_freq_max_hz: Any = None,
) -> Tuple[Optional[float], Optional[float]]:
    """Return custom bounds, or the active preset bounds when no custom range exists."""
    settings = get_effective_item_spectrogram_render_settings(
        item,
        cfg,
        custom_freq_min_hz=custom_freq_min_hz,
        custom_freq_max_hz=custom_freq_max_hz,
    )
    if settings.get("custom_frequency_override_applied") or settings.get("active_preset"):
        return float(settings["freq_min_hz"]), float(settings["freq_max_hz"])
    return _optional_float(custom_freq_min_hz), _optional_float(custom_freq_max_hz)


def _prepare_spectrogram_plot_axes(spectrogram_data: Dict[str, np.ndarray]) -> Dict[str, Any]:
    psd = spectrogram_data["psd"]
    freq = spectrogram_data["freq"]
    time = spectrogram_data["time"]

    clip_time = spectrogram_data.get("_time_reference") == "audio_start"
    if len(time) > 0 and time[0] > 1000:
        clip_time = False
        time_plot = (time - time[0]) * 24 * 60
        x_label = "Time (minutes)"
        x_to_seconds = 60.0
    elif clip_time:
        # Spectrograms generated from audio: seconds into the clip, so box
        # times, the audio clock and the axis agree (annotation_times.py).
        time_plot = time
        x_label = "Time (seconds)"
        x_to_seconds = 1.0
    else:
        time_plot = time - time[0] if len(time) > 0 else time
        x_label = "Time (seconds)"
        x_to_seconds = 1.0

    if len(freq) > 0:
        max_f = float(np.max(freq))
        if max_f > 1000:
            freq_plot = freq / 1000
            y_unit = "kHz"
            y_to_hz = 1000.0
        elif max_f > 2:
            freq_plot = freq
            y_unit = "Hz"
            y_to_hz = 1.0
        else:
            freq_plot = freq
            y_unit = "kHz"
            y_to_hz = 1000.0
    else:
        freq_plot = freq
        y_unit = "Hz"
        y_to_hz = 1.0

    return {
        "psd": psd,
        "clip_time": clip_time,
        "time_plot": np.asarray(time_plot),
        "x_label": x_label,
        "x_to_seconds": x_to_seconds,
        "freq_plot": np.asarray(freq_plot),
        "y_unit": y_unit,
        "y_to_hz": y_to_hz,
    }


# How automatic contrast is chosen (config display.auto_contrast), set once at
# start-up (register_sections.py). "percentile": the spectrogram's 2nd to 98th
# percentile. "background": from below_db under the spectrogram's median level
# (its background) to above_db over it. Levels are dB relative to each clip's
# loudest bin, so the same numbers fall differently from clip to clip; tying the
# range to each clip's background shows calls the same way in loud and quiet clips.
_AUTO_CONTRAST = {"mode": "percentile", "below_db": 3.0, "above_db": 12.0}
# Power floored at 1e-10 of the clip's loudest bin: digital silence.
_SILENT_DB = -100.0
# How spectrograms are prepared for display (config display.equalize_frequencies
# and display.shrink), set once at start-up like the contrast.
# - equalize_frequencies: each frequency row is shown against its own
#   background (its quieter quarter over the clip, EQUALIZE_PERCENTILE), so
#   ocean noise that is louder at some frequencies than others no longer
#   washes out calls in the loud band.
# - shrink: how a spectrogram with more frames than screen pixels is shrunk,
#   "average" (Lanczos) or "peak" (each pixel's loudest frame, so clicks stay).
_DISPLAY_PROCESSING = {"equalize_frequencies": False, "shrink": "average"}
# A row's background for equalizing: its 25th percentile over time, as the
# detectors' front end removes, so a call filling up to three quarters of the
# clip at its frequency (a long tonal call) is not taken for background.
EQUALIZE_PERCENTILE = 25.0


def _clear_render_caches() -> None:
    for lock, cache in (
        (_SPECTROGRAM_CACHE_LOCK, spectrogram_cache),
        (_AUDIO_SPECTROGRAM_CACHE_LOCK, audio_spectrogram_cache),
        (_IMAGE_CACHE_LOCK, image_cache),
        (_HEADER_CACHE_LOCK, spectrogram_header_cache),
    ):
        with lock:
            cache.clear()


def set_auto_contrast(settings: Optional[Dict[str, Any]]) -> None:
    """Use ``settings`` (``{"mode", "below_db", "above_db"}``, app/config.py) for
    automatic contrast. Cached spectrograms and images carry the old ranges,
    so the caches are emptied when the setting changes."""
    settings = settings if isinstance(settings, dict) else {}
    updated = {
        "mode": "background" if settings.get("mode") == "background" else "percentile",
        "below_db": float(settings.get("below_db", 3.0)),
        "above_db": float(settings.get("above_db", 12.0)),
    }
    if updated == _AUTO_CONTRAST:
        return
    _AUTO_CONTRAST.update(updated)
    _clear_render_caches()


def set_display_processing(settings: Optional[Dict[str, Any]]) -> None:
    """Use ``settings`` (``{"equalize_frequencies", "shrink"}``, app/config.py
    display section) for every spectrogram drawn from here on. Cached
    spectrograms and images were drawn the old way, so the caches are emptied
    when the setting changes."""
    settings = settings if isinstance(settings, dict) else {}
    updated = {
        "equalize_frequencies": bool(settings.get("equalize_frequencies", False)),
        "shrink": "peak" if settings.get("shrink") == "peak" else "average",
    }
    if updated == _DISPLAY_PROCESSING:
        return
    _DISPLAY_PROCESSING.update(updated)
    _clear_render_caches()


def equalize_frequency_rows(psd: np.ndarray) -> np.ndarray:
    """Each frequency row less its background (the row's EQUALIZE_PERCENTILE
    level over time), so every row's noise sits at the same level and a call
    shows as its height over the noise at its own frequency. Digital silence
    stays at _SILENT_DB, below any colour scale."""
    levels = np.asarray(psd, dtype=np.float32)
    background = _heard_levels(levels, 1, EQUALIZE_PERCENTILE)[:, np.newaxis]
    equalized = np.where(levels > _SILENT_DB, levels - background, _SILENT_DB)
    return np.asarray(equalized, dtype=np.float32)


def _compute_color_limit_summary(psd: np.ndarray) -> Dict[str, float]:
    psd = np.asarray(psd)
    # NaN and infinities show in the extremes, so most spectrograms, which have
    # none, are measured without copying them first.
    extremes = (float(psd.min()), float(psd.max())) if psd.size else (np.nan, np.nan)
    psd_valid = psd.reshape(-1) if np.isfinite(extremes).all() else psd[np.isfinite(psd)]
    if len(psd_valid) > 0:
        data_min = float(np.min(psd_valid)) if psd_valid.size != psd.size else extremes[0]
        data_max = float(np.max(psd_valid)) if psd_valid.size != psd.size else extremes[1]
        if _AUTO_CONTRAST["mode"] == "background":
            heard = psd_valid if data_min > _SILENT_DB else psd_valid[psd_valid > _SILENT_DB]
            background = _exact_median(heard if heard.size else psd_valid)
            auto_min = background - _AUTO_CONTRAST["below_db"]
            auto_max = background + _AUTO_CONTRAST["above_db"]
        else:
            auto_min, auto_max = (float(value) for value in np.percentile(psd_valid, [2, 98]))
            if auto_max - auto_min < 0.1:
                auto_min = data_min
                auto_max = data_max
    else:
        data_min, data_max = -60.0, 0.0
        auto_min, auto_max = -60.0, 0.0

    if auto_max <= auto_min:
        auto_max = auto_min + 1.0
    if data_max <= data_min:
        data_max = data_min + 1.0

    return {
        "data_min": data_min,
        "data_max": data_max,
        "auto_min": auto_min,
        "auto_max": auto_max,
    }


def _prepare_cached_spectrogram(spec):
    """Compute exact contrast statistics once for a cached, immutable PSD,
    equalizing its frequency rows first when the display asks for it."""
    if isinstance(spec, dict) and isinstance(spec.get("psd"), np.ndarray):
        if _DISPLAY_PROCESSING["equalize_frequencies"]:
            spec["psd"] = equalize_frequency_rows(spec["psd"])
            spec["_frequencies_equalized"] = True
        spec["_color_summary"] = _compute_color_limit_summary(spec["psd"])
    return spec


def _spectrogram_color_summary(spec):
    summary = spec.get("_color_summary")
    return summary if isinstance(summary, dict) else _compute_color_limit_summary(spec["psd"])


def summarize_spectrogram_display_ranges(
    spectrogram_data: Optional[Dict[str, np.ndarray]],
) -> Dict[str, float]:
    if spectrogram_data is None:
        return {}

    plot_axes = _prepare_spectrogram_plot_axes(spectrogram_data)
    freq_plot = np.asarray(plot_axes["freq_plot"], dtype=np.float64)
    finite_freq = freq_plot[np.isfinite(freq_plot)] if freq_plot.size else np.asarray([], dtype=np.float64)

    if finite_freq.size:
        freq_data_min_plot = float(np.min(finite_freq))
        freq_data_max_plot = float(np.max(finite_freq))
    else:
        freq_data_min_plot = 0.0
        freq_data_max_plot = 1.0

    positive_freq = finite_freq[finite_freq > 0]
    if positive_freq.size:
        freq_positive_min_plot = float(np.min(positive_freq))
    else:
        freq_positive_min_plot = 0.001 if plot_axes["y_unit"] == "kHz" else 0.1

    color_summary = _spectrogram_color_summary(spectrogram_data)
    y_to_hz = float(plot_axes["y_to_hz"])

    return {
        "freq_data_min_hz": float(freq_data_min_plot * y_to_hz),
        "freq_data_max_hz": float(freq_data_max_plot * y_to_hz),
        "freq_positive_min_hz": float(freq_positive_min_plot * y_to_hz),
        "color_data_min": float(color_summary["data_min"]),
        "color_data_max": float(color_summary["data_max"]),
        "color_auto_min": float(color_summary["auto_min"]),
        "color_auto_max": float(color_summary["auto_max"]),
    }


def summarize_item_existing_spectrogram_ranges(
    item: Optional[Dict[str, Any]],
) -> Dict[str, float]:
    """Summarize the uncropped stored spectrogram when one is available."""
    if not isinstance(item, dict):
        return {}

    mat_path = item.get("mat_path")
    existing = load_spectrogram_cached(mat_path) if mat_path else None
    return summarize_spectrogram_display_ranges(existing)


def summarize_item_available_frequency_range(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, float]:
    """Describe the recording's full frequency range, independent of the active render crop."""
    if not isinstance(item, dict):
        return {}

    existing_summary = summarize_item_existing_spectrogram_ranges(item)
    if existing_summary:
        return {
            "freq_data_min_hz": float(existing_summary["freq_data_min_hz"]),
            "freq_data_max_hz": float(existing_summary["freq_data_max_hz"]),
            "freq_positive_min_hz": float(existing_summary["freq_positive_min_hz"]),
        }

    audio_path = item.get("audio_path")
    if not audio_path or not os.path.exists(audio_path):
        return {}
    try:
        sample_rate = float(sf.info(audio_path).samplerate)
    except Exception:
        return {}
    if not np.isfinite(sample_rate) or sample_rate <= 0.0:
        return {}

    render_cfg = get_spectrogram_render_settings(cfg)
    win_dur_s = max(0.001, float(render_cfg.get("win_dur_s", 1.0)))
    return {
        "freq_data_min_hz": 0.0,
        "freq_data_max_hz": sample_rate / 2.0,
        "freq_positive_min_hz": max(0.001, 1.0 / win_dur_s),
    }


def _resolve_color_limits(
    *,
    color_min: Any,
    color_max: Any,
    auto_min: float,
    auto_max: float,
) -> Tuple[float, float]:
    zmin = _optional_float(color_min)
    zmax = _optional_float(color_max)
    if zmin is None:
        zmin = float(auto_min)
    if zmax is None:
        zmax = float(auto_max)
    if zmax <= zmin:
        zmin = float(auto_min)
        zmax = float(auto_max)
    if zmax <= zmin:
        zmax = zmin + 1.0
    return float(zmin), float(zmax)


def _resolve_y_axis_window(
    *,
    freq_plot: np.ndarray,
    y_to_hz: float,
    y_unit: str,
    y_axis_scale: str,
    y_axis_min_hz: Any,
    y_axis_max_hz: Any,
) -> Dict[str, float]:
    if len(freq_plot):
        finite_freq = np.asarray(freq_plot[np.isfinite(freq_plot)], dtype=np.float64)
    else:
        finite_freq = np.asarray([], dtype=np.float64)

    if finite_freq.size:
        data_min_plot = float(np.min(finite_freq))
        data_max_plot = float(np.max(finite_freq))
    else:
        data_min_plot = 0.0
        data_max_plot = 1.0

    min_allowed_plot = data_min_plot
    if y_axis_scale == "log":
        positive_freq = finite_freq[finite_freq > 0]
        if positive_freq.size:
            min_allowed_plot = float(np.min(positive_freq))
        else:
            min_allowed_plot = 0.001 if y_unit == "kHz" else 0.1
        data_min_plot = max(min_allowed_plot, data_min_plot)
        data_max_plot = max(min_allowed_plot, data_max_plot)

    default_min_hz = data_min_plot * y_to_hz
    default_max_hz = data_max_plot * y_to_hz
    requested_min_hz = _optional_float(y_axis_min_hz)
    requested_max_hz = _optional_float(y_axis_max_hz)

    lower_plot = data_min_plot if requested_min_hz is None else requested_min_hz / y_to_hz
    upper_plot = data_max_plot if requested_max_hz is None else requested_max_hz / y_to_hz

    lower_plot = max(min_allowed_plot, min(data_max_plot, float(lower_plot)))
    upper_plot = max(min_allowed_plot, min(data_max_plot, float(upper_plot)))

    if upper_plot <= lower_plot:
        lower_plot = data_min_plot
        upper_plot = data_max_plot
    if upper_plot <= lower_plot:
        upper_plot = lower_plot * 10.0 if y_axis_scale == "log" else lower_plot + 1.0

    return {
        "data_min_hz": float(default_min_hz),
        "data_max_hz": float(default_max_hz),
        "positive_min_hz": float(min_allowed_plot * y_to_hz),
        "display_min_hz": float(lower_plot * y_to_hz),
        "display_max_hz": float(upper_plot * y_to_hz),
        "display_min_plot": float(lower_plot),
        "display_max_plot": float(upper_plot),
    }


def _load_mat(mat_path: str):
    try:
        mat_data = sio.loadmat(mat_path)
    except Exception as exc:
        logger.error("Error loading %s: %s", mat_path, exc)
        return None

    # Try new format first (from whale-call-analysis download script)
    if "PdB_norm" in mat_data or "P" in mat_data:
        psd = mat_data.get("PdB_norm", mat_data.get("P"))
        freq = mat_data.get("F", np.array([[0]]))
        time = mat_data.get("T", np.array([[0]]))
        
        # Handle different array shapes
        psd = np.squeeze(psd)
        freq = np.squeeze(freq)
        time = np.squeeze(time)
        
        # Handle NaN and inf values
        psd = np.nan_to_num(psd, nan=0.0, neginf=0.0, posinf=0.0)
        
        return {"psd": psd, "freq": freq, "time": time}

    # Try ONC SpectData format
    if "SpectData" in mat_data:
        data = mat_data["SpectData"]
        psd = data["PSD"][0, 0]
        freq = data["frequency"][0, 0].flatten()
        time = data["time"][0, 0].flatten()

        valid_mask = (psd != -np.inf)
        psd[~valid_mask] = 0
        psd = np.nan_to_num(psd, nan=0.0)

        return {"psd": psd, "freq": freq, "time": time}
    
    logger.warning("Unknown MAT format for %s, keys: %s", mat_path, list(mat_data.keys()))
    return None


def _file_signature(path: str) -> Tuple[str, int, int]:
    st = os.stat(path)
    return (os.path.abspath(path), int(st.st_mtime_ns), int(st.st_size))


def _mat_source_key(mat_path: str) -> Tuple[Any, ...]:
    try:
        return ("mat", *_file_signature(mat_path))
    except OSError:
        return ("mat", os.path.abspath(mat_path))


def _audio_spectrogram_cache_key(
    audio_path: str,
    *,
    win_dur_s: float,
    overlap: float,
    freq_min_hz: float,
    freq_max_hz: float,
) -> Tuple[Any, ...]:
    return (
        _file_signature(audio_path),
        float(win_dur_s),
        float(overlap),
        float(freq_min_hz),
        float(freq_max_hz),
        "torch_cpu_stft_v2",
    )


def _downsample_audio_for_requested_band(
    audio: np.ndarray,
    sample_rate: int,
    *,
    freq_max_hz: float,
) -> Tuple[np.ndarray, int]:
    if sample_rate <= 0:
        return audio, sample_rate

    # The fin whale review defaults only need the low-frequency band. Reducing
    # the sample rate before STFT avoids computing thousands of unused bins.
    target_rate = int(min(sample_rate, max(512, math.ceil(float(freq_max_hz) * 4.0))))
    if target_rate <= 0 or target_rate >= sample_rate:
        return audio, sample_rate

    common = math.gcd(int(sample_rate), target_rate)
    up = target_rate // common
    down = int(sample_rate) // common
    try:
        downsampled = scipy_signal.resample_poly(audio, up, down)
    except Exception as exc:
        logger.warning("Audio downsampling failed for spectrogram generation: %s", exc)
        return audio, sample_rate

    return np.asarray(downsampled, dtype=np.float32), target_rate


# Cells of one block of frames' full spectrum (about 32 MB as complex numbers).
_STFT_BLOCK_CELLS = 4_000_000


def _band_levels_db(
    audio: np.ndarray, win_len: int, hop_len: int, row_start: int, row_end: int
) -> np.ndarray:
    """Levels of frequency rows ``row_start:row_end`` in dB under the loudest
    bin at any frequency.

    Worked out a block of frames at a time, keeping only the rows asked for:
    the same numbers as transforming the whole clip at once, which needs many
    times the memory and slows to a crawl when several clips are drawn together."""
    samples = torch.from_numpy(np.asarray(audio, dtype=np.float32))
    window = torch.hann_window(win_len, periodic=True, dtype=torch.float32, device="cpu")
    frames = 1 + (samples.numel() - win_len) // hop_len
    levels = np.empty((row_end - row_start, frames), dtype=np.float32)
    levels_t = torch.from_numpy(levels)
    block = max(32, _STFT_BLOCK_CELLS // (win_len // 2 + 1))
    max_power = 0.0
    with torch.inference_mode():
        for start in range(0, frames, block):
            end = min(frames, start + block)
            spectrum = torch.stft(
                samples[start * hop_len:(end - 1) * hop_len + win_len],
                n_fft=win_len,
                hop_length=hop_len,
                win_length=win_len,
                window=window,
                center=False,
                return_complex=True,
            )
            power = torch.abs(spectrum).pow(2.0)
            max_power = max(max_power, float(power.max().item()))
            levels_t[:, start:end] = power[row_start:row_end]
        if max_power > 0.0:
            for start in range(0, levels.shape[0], 64):
                rows = levels_t[start:start + 64]
                rows.copy_(10.0 * torch.log10(torch.clamp(rows / max_power, min=1e-10)))
        else:
            levels.fill(-100.0)
    return levels


def _load_audio_spectrogram_torch(
    audio_path: str,
    *,
    win_dur_s: float,
    overlap: float,
    freq_min_hz: float,
    freq_max_hz: float,
) -> Optional[Dict[str, np.ndarray]]:
    global _TORCH_MISSING_WARNED
    if torch is None:
        if not _TORCH_MISSING_WARNED:
            logger.warning(
                "PyTorch is not available in this environment. "
                "Reinstall the app dependencies to enable on-the-fly audio spectrogram generation."
            )
            _TORCH_MISSING_WARNED = True
        return None

    try:
        audio, sample_rate = sf.read(audio_path, dtype="float32", always_2d=False)
    except Exception as exc:
        logger.error("Error reading audio %s: %s", audio_path, exc)
        return None

    audio = np.asarray(audio, dtype=np.float32)
    if audio.ndim == 2:
        audio = np.mean(audio, axis=1, dtype=np.float32)
    if audio.size == 0 or sample_rate <= 0:
        return None

    source_sample_rate_hz = int(sample_rate)
    source_nyquist_hz = 0.5 * float(source_sample_rate_hz)
    sr = source_sample_rate_hz
    audio, sr = _downsample_audio_for_requested_band(
        audio,
        sr,
        freq_max_hz=float(freq_max_hz),
    )
    win_len = max(8, int(round(float(win_dur_s) * float(sr))))
    hop_len = int(round((1.0 - float(overlap)) * float(win_len)))
    hop_len = max(1, hop_len)
    if audio.size < win_len:
        audio = np.pad(audio, (0, win_len - audio.size), mode="constant", constant_values=0.0)

    freq = torch.fft.rfftfreq(win_len, d=1.0 / float(sr)).cpu().numpy().astype(np.float64)
    freq_mask = (freq >= float(freq_min_hz)) & (freq <= float(freq_max_hz))
    if not np.any(freq_mask):
        logger.warning(
            "No frequency bins in requested range [%.2f, %.2f] Hz for %s",
            float(freq_min_hz),
            float(freq_max_hz),
            audio_path,
        )
        return None
    # Frequencies ascend, so the requested band is one run of rows.
    in_band = np.flatnonzero(freq_mask)
    psd = _band_levels_db(audio, win_len, hop_len, int(in_band[0]), int(in_band[-1]) + 1)
    frames = psd.shape[1]
    time = ((np.arange(frames, dtype=np.float64) * float(hop_len)) + (0.5 * float(win_len))) / float(sr)

    return {
        "psd": psd,
        "freq": freq[freq_mask].astype(np.float64),
        "time": time.astype(np.float64),
        # Frame centres in seconds from the start of the clip's audio.
        "_time_reference": "audio_start",
        "_source_sample_rate_hz": source_sample_rate_hz,
        "_source_nyquist_hz": source_nyquist_hz,
        "_requested_freq_max_hz": float(freq_max_hz),
        "_frequency_limited_by_nyquist": bool(float(freq_max_hz) > source_nyquist_hz),
    }


def _with_render_source(
    spec: Optional[Dict[str, np.ndarray]],
    *,
    source: str,
    reason: Optional[str] = None,
) -> Optional[Dict[str, np.ndarray]]:
    if spec is None:
        return None
    out = dict(spec)
    out["_render_source"] = str(source)
    if reason:
        out["_render_reason"] = str(reason)
    return out


def _warn_audio_fallback_once(reason: str) -> None:
    reason = str(reason or "unknown")
    if reason in _AUDIO_FALLBACK_WARNED:
        return
    _AUDIO_FALLBACK_WARNED.add(reason)
    logger.warning(
        "Audio-generated spectrogram requested but falling back to existing spectrogram (%s).",
        reason,
    )


def load_audio_spectrogram_cached(
    audio_path: str,
    *,
    win_dur_s: float,
    overlap: float,
    freq_min_hz: float,
    freq_max_hz: float,
) -> Optional[Dict[str, np.ndarray]]:
    if not audio_path or not os.path.exists(audio_path):
        return None
    key = _audio_spectrogram_cache_key(
        audio_path,
        win_dur_s=win_dur_s,
        overlap=overlap,
        freq_min_hz=freq_min_hz,
        freq_max_hz=freq_max_hz,
    )
    return _get_or_compute_cached(
        audio_spectrogram_cache,
        key,
        _AUDIO_SPECTROGRAM_CACHE_LOCK,
        _AUDIO_SPECTROGRAM_INFLIGHT,
        lambda: _prepare_cached_spectrogram(_load_audio_spectrogram_torch(
            audio_path,
            win_dur_s=win_dur_s,
            overlap=overlap,
            freq_min_hz=freq_min_hz,
            freq_max_hz=freq_max_hz,
        )),
    )


def load_spectrogram_cached(mat_path: str):
    if not mat_path or not os.path.exists(mat_path):
        return None
    key = _mat_source_key(mat_path)
    return _get_or_compute_cached(
        spectrogram_cache,
        key,
        _SPECTROGRAM_CACHE_LOCK,
        _SPECTROGRAM_INFLIGHT,
        lambda: _prepare_cached_spectrogram(_load_mat(mat_path)),
    )


def resolve_item_spectrogram_with_key(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
) -> Tuple[Optional[Dict[str, np.ndarray]], Optional[Tuple[Any, ...]]]:
    if not isinstance(item, dict):
        return None, None

    render_cfg = get_effective_item_spectrogram_render_settings(
        item,
        cfg,
        custom_freq_min_hz=y_axis_min_hz,
        custom_freq_max_hz=y_axis_max_hz,
    )
    source = render_cfg.get("source", SPECTROGRAM_SOURCE_EXISTING)
    mat_path = item.get("mat_path")
    audio_path = item.get("audio_path")

    if source == SPECTROGRAM_SOURCE_AUDIO_GENERATED:
        if audio_path and os.path.exists(audio_path):
            key = _audio_spectrogram_cache_key(
                audio_path,
                win_dur_s=float(render_cfg["win_dur_s"]),
                overlap=float(render_cfg["overlap"]),
                freq_min_hz=float(render_cfg["freq_min_hz"]),
                freq_max_hz=float(render_cfg["freq_max_hz"]),
            )
            spec = load_audio_spectrogram_cached(
                audio_path,
                win_dur_s=float(render_cfg["win_dur_s"]),
                overlap=float(render_cfg["overlap"]),
                freq_min_hz=float(render_cfg["freq_min_hz"]),
                freq_max_hz=float(render_cfg["freq_max_hz"]),
            )
            if spec is not None:
                return _with_render_source(spec, source="audio_generated"), ("audio", key)
        if mat_path and os.path.exists(mat_path):
            spec = load_spectrogram_cached(mat_path)
            fallback_reason = "audio_unavailable_or_torch_missing"
            _warn_audio_fallback_once(fallback_reason)
            return (
                _with_render_source(spec, source="existing_fallback", reason=fallback_reason),
                (*_mat_source_key(mat_path), fallback_reason),
            )
        _warn_audio_fallback_once("no_audio_no_mat")
        return None, None

    # Default: use existing spectrogram first.
    if mat_path and os.path.exists(mat_path):
        spec = load_spectrogram_cached(mat_path)
        return _with_render_source(spec, source="existing"), _mat_source_key(mat_path)
    if audio_path and os.path.exists(audio_path):
        key = _audio_spectrogram_cache_key(
            audio_path,
            win_dur_s=float(render_cfg["win_dur_s"]),
            overlap=float(render_cfg["overlap"]),
            freq_min_hz=float(render_cfg["freq_min_hz"]),
            freq_max_hz=float(render_cfg["freq_max_hz"]),
        )
        spec = load_audio_spectrogram_cached(
            audio_path,
            win_dur_s=float(render_cfg["win_dur_s"]),
            overlap=float(render_cfg["overlap"]),
            freq_min_hz=float(render_cfg["freq_min_hz"]),
            freq_max_hz=float(render_cfg["freq_max_hz"]),
        )
        return _with_render_source(spec, source="audio_fallback"), ("audio-fallback", key)
    return None, None


def resolve_item_spectrogram(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
) -> Optional[Dict[str, np.ndarray]]:
    spec, _ = resolve_item_spectrogram_with_key(
        item,
        cfg,
        y_axis_min_hz=y_axis_min_hz,
        y_axis_max_hz=y_axis_max_hz,
    )
    return spec


def _spectrogram_header(spec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """``spec`` without its levels: "psd" keeps its shape but holds no data."""
    if spec is None:
        return None
    psd = np.asarray(spec["psd"])
    header = {name: value for name, value in spec.items() if name != "psd"}
    header["psd"] = np.broadcast_to(np.zeros((), dtype=psd.dtype), psd.shape)
    header["_header_only"] = True
    header["_color_summary"] = dict(_spectrogram_color_summary(spec))
    return header


def _pack_spectrogram_header(header: Dict[str, Any]) -> Optional[bytes]:
    arrays = {
        name: value for name, value in header.items()
        if isinstance(value, np.ndarray) and name != "psd"
    }
    details = {
        "shape": list(header["psd"].shape),
        "dtype": header["psd"].dtype.str,
        "values": {name: value for name, value in header.items() if name != "psd" and name not in arrays},
    }
    buffer = BytesIO()
    try:
        text = json.dumps(details).encode("utf-8")
        np.savez(buffer, _details=np.frombuffer(text, dtype=np.uint8), **arrays)
    except (TypeError, ValueError):
        return None
    return buffer.getvalue()


def _unpack_spectrogram_header(data: Optional[bytes]) -> Optional[Dict[str, Any]]:
    if not data:
        return None
    try:
        with np.load(BytesIO(data), allow_pickle=False) as stored:
            details = json.loads(stored["_details"].tobytes().decode("utf-8"))
            header = {name: stored[name] for name in stored.files if name != "_details"}
        header.update(details["values"])
        header["psd"] = np.broadcast_to(
            np.zeros((), dtype=np.dtype(details["dtype"])), tuple(details["shape"])
        )
    except Exception:
        logger.warning("Ignoring an unreadable spectrogram header in the render cache")
        return None
    return header


def _drawn_from_own_source(spec: Optional[Dict[str, Any]], source_key: Any) -> bool:
    """False for a stand-in, such as a stored spectrogram shown because the
    audio could not be read just now: those are not kept on disk."""
    if not isinstance(spec, dict) or not isinstance(source_key, tuple) or not source_key:
        return False
    return spec.get("_render_source") == {
        "audio": "audio_generated", "mat": "existing", "audio-fallback": "audio_fallback",
    }.get(source_key[0])


def resolve_item_spectrogram_header(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
) -> Optional[Dict[str, Any]]:
    """A clip's axes, size and contrast, without loading or computing its
    spectrogram again when they are already known."""
    limits = {"y_axis_min_hz": y_axis_min_hz, "y_axis_max_hz": y_axis_max_hz}
    source_key = _item_spectrogram_generation_key(item, cfg, **limits)
    if source_key is None:
        return _spectrogram_header(resolve_item_spectrogram(item, cfg, **limits))
    source = get_spectrogram_render_settings(cfg).get("source")
    cache_key = ("header", source, source_key)

    def _load():
        digest = _render_digest("header", cache_key)
        header = _unpack_spectrogram_header(_render_disk_cache.get(digest))
        if header is None:
            header = _spectrogram_header(resolve_item_spectrogram(item, cfg, **limits))
            if _drawn_from_own_source(header, source_key):
                packed = _pack_spectrogram_header(header)
                if packed:
                    _render_disk_cache.put(digest, packed)
        return header

    header = _get_or_compute_cached(
        spectrogram_header_cache, cache_key, _HEADER_CACHE_LOCK, _HEADER_INFLIGHT, _load
    )
    if header is None:
        with _HEADER_CACHE_LOCK:
            spectrogram_header_cache.pop(cache_key, None)
    return header


def spectrogram_time_span(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
) -> Optional[Tuple[float, float]]:
    """Seconds into the clip of the first and last frame centres.

    Plots start their time axis at their own first frame (``time - time[0]``),
    which is half a window into the clip, so ranges with different windows
    need this to line up.
    """
    spectrogram = resolve_item_spectrogram_header(
        item,
        cfg,
        y_axis_min_hz=y_axis_min_hz,
        y_axis_max_hz=y_axis_max_hz,
    )
    times = np.asarray((spectrogram or {}).get("time", []), dtype=np.float64)
    # Existing spectrogram files can carry datenums instead of seconds.
    if times.size == 0 or not np.all(np.isfinite(times[[0, -1]])) or times[0] > 1000:
        return None
    return float(times[0]), float(times[-1])


def resolve_item_modal_matrix(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
) -> Optional[np.ndarray]:
    spectrogram = resolve_item_spectrogram(
        item,
        cfg,
        y_axis_min_hz=y_axis_min_hz,
        y_axis_max_hz=y_axis_max_hz,
    )
    if spectrogram is None:
        return None
    plot_axes = _prepare_spectrogram_plot_axes(spectrogram)
    return np.ascontiguousarray(plot_axes["psd"], dtype="<f4")


def estimate_page_audio_generation_work(
    items: Any,
    cfg: Optional[Dict[str, Any]],
    *,
    colormap: str = "default",
    y_axis_scale: str = "linear",
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
) -> Dict[str, Any]:
    render_cfg = get_spectrogram_render_settings(cfg)
    source = str(render_cfg.get("source", SPECTROGRAM_SOURCE_EXISTING))
    page_items = items if isinstance(items, list) else []
    total = len(page_items)

    status: Dict[str, Any] = {
        "source": source,
        "total": int(total),
        "eligible": 0,
        "pending": 0,
        "params": {
            "win_dur_s": float(render_cfg["win_dur_s"]),
            "overlap": float(render_cfg["overlap"]),
            "freq_min_hz": float(render_cfg["freq_min_hz"]),
            "freq_max_hz": float(render_cfg["freq_max_hz"]),
            "colormap": str(colormap or "default"),
        },
    }

    if source != SPECTROGRAM_SOURCE_AUDIO_GENERATED:
        return status
    if torch is None:
        return status

    item_render_settings = []
    for item in page_items:
        item_render_cfg = get_effective_item_spectrogram_render_settings(
            item,
            cfg,
            custom_freq_min_hz=y_axis_min_hz,
            custom_freq_max_hz=y_axis_max_hz,
        )
        item_render_settings.append(item_render_cfg)
        audio_key = _item_audio_generation_key(
            item,
            render_cfg=item_render_cfg,
        )
        if audio_key is None:
            continue
        status["eligible"] += 1
        image_key = _item_image_generation_key(
            item,
            cfg,
            colormap=colormap,
            y_axis_scale=y_axis_scale,
            y_axis_min_hz=y_axis_min_hz,
            y_axis_max_hz=y_axis_max_hz,
            color_min=color_min,
            color_max=color_max,
        )
        if image_key is None or not _cache_contains(image_cache, image_key, _IMAGE_CACHE_LOCK):
            status["pending"] += 1

    if any(settings.get("item_override_applied") for settings in item_render_settings):
        status["params"]["item_specific"] = True
    if any(settings.get("custom_frequency_override_applied") for settings in item_render_settings):
        status["params"]["custom_frequency"] = True

    return status


def _item_spectrogram_generation_key(
    item: Any,
    cfg: Optional[Dict[str, Any]],
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
) -> Optional[Tuple[Any, ...]]:
    if not isinstance(item, dict):
        return None

    render_cfg = get_effective_item_spectrogram_render_settings(
        item,
        cfg,
        custom_freq_min_hz=y_axis_min_hz,
        custom_freq_max_hz=y_axis_max_hz,
    )
    source = str(render_cfg.get("source", SPECTROGRAM_SOURCE_EXISTING))
    if source == SPECTROGRAM_SOURCE_AUDIO_GENERATED:
        audio_key = _item_audio_generation_key(item, render_cfg=render_cfg)
        if audio_key is not None:
            return ("audio", audio_key)

    mat_path = item.get("mat_path")
    if mat_path and os.path.exists(mat_path):
        return _mat_source_key(mat_path)

    audio_path = item.get("audio_path")
    if audio_path and os.path.exists(audio_path):
        try:
            audio_key = _audio_spectrogram_cache_key(
                audio_path,
                win_dur_s=float(render_cfg["win_dur_s"]),
                overlap=float(render_cfg["overlap"]),
                freq_min_hz=float(render_cfg["freq_min_hz"]),
                freq_max_hz=float(render_cfg["freq_max_hz"]),
            )
        except Exception:
            return None
        return ("audio-fallback", audio_key)

    return None


def _item_audio_generation_key(
    item: Any,
    *,
    render_cfg: Dict[str, Any],
) -> Optional[Tuple[Any, ...]]:
    if not isinstance(item, dict):
        return None

    source = str(render_cfg.get("source", SPECTROGRAM_SOURCE_EXISTING))
    audio_path = item.get("audio_path")
    if source != SPECTROGRAM_SOURCE_AUDIO_GENERATED or torch is None:
        return None
    if not audio_path or not os.path.exists(audio_path):
        return None
    try:
        return _audio_spectrogram_cache_key(
            audio_path,
            win_dur_s=float(render_cfg["win_dur_s"]),
            overlap=float(render_cfg["overlap"]),
            freq_min_hz=float(render_cfg["freq_min_hz"]),
            freq_max_hz=float(render_cfg["freq_max_hz"]),
        )
    except Exception:
        return None


def _item_image_generation_key(
    item: Any,
    cfg: Optional[Dict[str, Any]],
    *,
    colormap: str = "default",
    y_axis_scale: str = "linear",
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
) -> Optional[Tuple[Any, ...]]:
    if not isinstance(item, dict):
        return None

    display_y_min_hz, display_y_max_hz = resolve_item_display_frequency_limits(
        item,
        cfg,
        custom_freq_min_hz=y_axis_min_hz,
        custom_freq_max_hz=y_axis_max_hz,
    )
    render_cfg = get_effective_item_spectrogram_render_settings(
        item,
        cfg,
        custom_freq_min_hz=y_axis_min_hz,
        custom_freq_max_hz=y_axis_max_hz,
    )
    source = str(render_cfg.get("source", SPECTROGRAM_SOURCE_EXISTING))
    source_key: Optional[Tuple[Any, ...]] = None

    if source == SPECTROGRAM_SOURCE_AUDIO_GENERATED:
        audio_key = _item_audio_generation_key(
            item,
            render_cfg=render_cfg,
        )
        if audio_key is not None:
            source_key = ("audio", audio_key)
    else:
        mat_path = item.get("mat_path")
        if mat_path and os.path.exists(mat_path):
            source_key = _mat_source_key(mat_path)

    if source_key is None:
        return None

    return (
        "item",
        source_key,
        str(colormap or "default"),
        str(y_axis_scale or "linear"),
        _display_limit_cache_token(display_y_min_hz),
        _display_limit_cache_token(display_y_max_hz),
        _display_limit_cache_token(color_min),
        _display_limit_cache_token(color_max),
    )


def prefetch_modal_spectrogram_in_background(
    item: Any,
    cfg: Optional[Dict[str, Any]],
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    priority: int = PRIORITY_THIS_PAGE,
    batch: Optional[int] = None,
) -> int:
    """Work out a clip's spectrogram while nobody is waiting for one."""
    limits = {"y_axis_min_hz": y_axis_min_hz, "y_axis_max_hz": y_axis_max_hz}
    spectrogram_key = _item_spectrogram_generation_key(item, cfg, **limits)
    if spectrogram_key is None:
        return 0
    return int(
        background_renderer.submit(
            ("modal_spectrogram", spectrogram_key),
            lambda: resolve_item_spectrogram_header(item, cfg, **limits),
            priority=priority,
            batch=background_renderer.new_batch() if batch is None else batch,
        )
    )


def _png_data_uri(png: Any) -> Optional[str]:
    if not isinstance(png, (bytes, bytearray)):
        return png or None
    return f"data:image/png;base64,{base64.b64encode(png).decode('ascii')}"


def generate_image_cached(
    mat_path: str,
    colormap: str = "default",
    y_axis_scale: str = "linear",
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
):
    cache_key = (
        _mat_source_key(mat_path),
        colormap,
        y_axis_scale,
        _display_limit_cache_token(y_axis_min_hz),
        _display_limit_cache_token(y_axis_max_hz),
        _display_limit_cache_token(color_min),
        _display_limit_cache_token(color_max),
    )
    return _get_or_compute_cached(
        image_cache,
        cache_key,
        _IMAGE_CACHE_LOCK,
        _IMAGE_INFLIGHT,
        lambda: _generate_image(
            mat_path,
            colormap,
            y_axis_scale,
            y_axis_min_hz=y_axis_min_hz,
            y_axis_max_hz=y_axis_max_hz,
            color_min=color_min,
            color_max=color_max,
        ),
    )


def _generate_image(
    mat_path: str,
    colormap: str = "default",
    y_axis_scale: str = "linear",
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
):
    spectrogram = load_spectrogram_cached(mat_path)
    if spectrogram is None:
        return None
    return _generate_image_from_spectrogram_data(
        spectrogram,
        colormap=colormap,
        y_axis_scale=y_axis_scale,
        y_axis_min_hz=y_axis_min_hz,
        y_axis_max_hz=y_axis_max_hz,
        color_min=color_min,
        color_max=color_max,
    )


def _item_image_key(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    colormap: str,
    y_axis_scale: str,
    y_axis_min_hz: Any,
    y_axis_max_hz: Any,
    color_min: Any,
    color_max: Any,
) -> Tuple[Optional[Tuple[Any, ...]], Any, Any]:
    """What a clip's image depends on, and the frequency limits it is drawn with."""
    limits = resolve_item_display_frequency_limits(
        item,
        cfg,
        custom_freq_min_hz=y_axis_min_hz,
        custom_freq_max_hz=y_axis_max_hz,
    )
    key = _item_image_generation_key(
        item,
        cfg,
        colormap=colormap,
        y_axis_scale=y_axis_scale,
        y_axis_min_hz=limits[0],
        y_axis_max_hz=limits[1],
        color_min=color_min,
        color_max=color_max,
    )
    if key is None:
        # Not drawn from the configured source; only trying shows from what.
        spectrogram, source_key = resolve_item_spectrogram_with_key(
            item, cfg, y_axis_min_hz=limits[0], y_axis_max_hz=limits[1]
        )
        if spectrogram is not None:
            key = (
                "item",
                source_key,
                str(colormap or "default"),
                str(y_axis_scale or "linear"),
                _display_limit_cache_token(limits[0]),
                _display_limit_cache_token(limits[1]),
                _display_limit_cache_token(color_min),
                _display_limit_cache_token(color_max),
            )
    return key, limits[0], limits[1]


def _cached_item_png(
    cache_key: Tuple[Any, ...],
    source_key: Any,
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    y_axis_min_hz: Any,
    y_axis_max_hz: Any,
    draw: Callable[[Dict[str, np.ndarray]], Optional[bytes]],
) -> Optional[bytes]:
    """The picture from memory, else from disk, else drawn now."""
    def _load_or_draw():
        digest = _render_digest("png", cache_key)
        png = _render_disk_cache.get(digest)
        if png is not None:
            return png
        spectrogram, _ = resolve_item_spectrogram_with_key(
            item, cfg, y_axis_min_hz=y_axis_min_hz, y_axis_max_hz=y_axis_max_hz
        )
        if spectrogram is None:
            return None
        png = draw(spectrogram)
        if png and _drawn_from_own_source(spectrogram, source_key):
            _render_disk_cache.put(digest, png)
        return png

    return _get_or_compute_cached(
        image_cache, cache_key, _IMAGE_CACHE_LOCK, _IMAGE_INFLIGHT, _load_or_draw
    )


def item_image_version(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    tile: Tuple[Any, ...] = (),
    colormap: str = "default",
    y_axis_scale: str = "linear",
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
) -> Optional[str]:
    """Names the picture a request gets (an ETag), without drawing it."""
    key, _, _ = _item_image_key(
        item, cfg, colormap=colormap, y_axis_scale=y_axis_scale,
        y_axis_min_hz=y_axis_min_hz, y_axis_max_hz=y_axis_max_hz,
        color_min=color_min, color_max=color_max,
    )
    return None if key is None else _render_digest("etag", (tuple(tile), key))[:32]


def render_item_image(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    colormap: str = "default",
    y_axis_scale: str = "linear",
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
) -> Optional[bytes]:
    """A clip's card image as PNG."""
    cache_key, display_y_min_hz, display_y_max_hz = _item_image_key(
        item, cfg, colormap=colormap, y_axis_scale=y_axis_scale,
        y_axis_min_hz=y_axis_min_hz, y_axis_max_hz=y_axis_max_hz,
        color_min=color_min, color_max=color_max,
    )
    if cache_key is None:
        return None
    return _cached_item_png(
        cache_key, cache_key[1], item, cfg, display_y_min_hz, display_y_max_hz,
        lambda spectrogram: _draw_card_png(
            spectrogram,
            colormap=colormap,
            y_axis_scale=y_axis_scale,
            y_axis_min_hz=display_y_min_hz,
            y_axis_max_hz=display_y_max_hz,
            color_min=color_min,
            color_max=color_max,
        ),
    )


def generate_item_image_cached(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    **display: Any,
) -> Optional[str]:
    """``render_item_image`` as a data URI."""
    return _png_data_uri(render_item_image(item, cfg, **display))


def render_item_modal_image(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    *,
    colormap: str = "default",
    y_axis_scale: str = "linear",
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
    tile_row_start: Any = None,
    tile_row_end: Any = None,
    tile_column_start: Any = None,
    tile_column_end: Any = None,
    max_width: Any = None,
    max_height: Any = None,
) -> Optional[bytes]:
    """Render a lossless PNG capped to the browser's useful display resolution."""
    base_key, display_y_min_hz, display_y_max_hz = _item_image_key(
        item, cfg, colormap=colormap, y_axis_scale=y_axis_scale,
        y_axis_min_hz=y_axis_min_hz, y_axis_max_hz=y_axis_max_hz,
        color_min=color_min, color_max=color_max,
    )
    if base_key is None:
        return None
    cache_key = (
        "modal_full_resolution",
        tile_row_start,
        tile_row_end,
        tile_column_start,
        tile_column_end,
        _bounded_modal_pixel_dimension(max_width),
        _bounded_modal_pixel_dimension(max_height),
    ) + tuple(base_key)
    return _cached_item_png(
        cache_key, base_key[1], item, cfg, display_y_min_hz, display_y_max_hz,
        lambda spectrogram: _draw_modal_png(
            spectrogram,
            colormap=colormap,
            color_min=color_min,
            color_max=color_max,
            tile_row_start=tile_row_start,
            tile_row_end=tile_row_end,
            tile_column_start=tile_column_start,
            tile_column_end=tile_column_end,
            max_width=max_width,
            max_height=max_height,
        ),
    )


def _generate_modal_image_from_spectrogram_data(
    spectrogram: Dict[str, np.ndarray], **display: Any
) -> Optional[str]:
    """``_draw_modal_png`` as a data URI."""
    return _png_data_uri(_draw_modal_png(spectrogram, **display))


def _draw_modal_png(
    spectrogram: Dict[str, np.ndarray],
    *,
    colormap: str,
    color_min: Any,
    color_max: Any,
    tile_row_start: Any = None,
    tile_row_end: Any = None,
    tile_column_start: Any = None,
    tile_column_end: Any = None,
    max_width: Any = None,
    max_height: Any = None,
) -> Optional[bytes]:
    plot_axes = _prepare_spectrogram_plot_axes(spectrogram)
    psd = np.asarray(plot_axes["psd"])
    requested_min = _optional_float(color_min)
    requested_max = _optional_float(color_max)
    if requested_min is not None and requested_max is not None and requested_max > requested_min:
        vmin, vmax = requested_min, requested_max
    else:
        color_summary = _spectrogram_color_summary(spectrogram)
        vmin, vmax = _resolve_color_limits(
            color_min=color_min,
            color_max=color_max,
            auto_min=color_summary["auto_min"],
            auto_max=color_summary["auto_max"],
        )
    rows, columns = psd.shape
    try:
        row_start = 0 if tile_row_start is None else int(tile_row_start)
        row_end = rows if tile_row_end is None else int(tile_row_end)
        column_start = 0 if tile_column_start is None else int(tile_column_start)
        column_end = columns if tile_column_end is None else int(tile_column_end)
    except (TypeError, ValueError):
        return None
    row_start = max(0, min(rows, row_start))
    row_end = max(row_start, min(rows, row_end))
    column_start = max(0, min(columns, column_start))
    column_end = max(column_start, min(columns, column_end))
    if row_end <= row_start or column_end <= column_start:
        return None
    rendered_psd = psd[row_start:row_end, column_start:column_end]
    rendered_psd = fit_modal_matrix_to_pixel_bounds(
        rendered_psd,
        max_width=max_width,
        max_height=max_height,
    )

    return encode_colormapped_png(rendered_psd, colormap=colormap, vmin=vmin, vmax=vmax)


def _generate_image_from_spectrogram_data(
    spectrogram: Optional[Dict[str, np.ndarray]], *args: Any, **display: Any
) -> Optional[str]:
    """``_draw_card_png`` as a data URI."""
    return _png_data_uri(_draw_card_png(spectrogram, *args, **display))


def _draw_card_png(
    spectrogram: Dict[str, np.ndarray],
    colormap: str = "default",
    y_axis_scale: str = "linear",
    *,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
) -> Optional[bytes]:
    if spectrogram is None:
        return None

    plot_axes = _prepare_spectrogram_plot_axes(spectrogram)
    psd = plot_axes["psd"]
    if _DISPLAY_PROCESSING["shrink"] == "peak":
        # Shrunk here, not by imshow's smoothing, so clicks survive the small card.
        psd = fit_modal_matrix_to_pixel_bounds(psd, max_width=int(GRID_IMAGE_INCHES * GRID_IMAGE_DPI))
    color_summary = _spectrogram_color_summary(spectrogram)

    with _MATPLOTLIB_RENDER_LOCK:
        fig = Figure(figsize=(GRID_IMAGE_INCHES, GRID_IMAGE_INCHES), facecolor="none")
        FigureCanvasAgg(fig)
        ax = fig.add_subplot(111)

        if colormap == "hydrophone":
            cmap_array = colmap_hyd_py(36, 3)
            cmap = mcolors.ListedColormap(cmap_array)
        else:
            cmap = "viridis"

        time_plot = plot_axes["time_plot"]
        freq_plot = np.asarray(plot_axes["freq_plot"], dtype=np.float64)
        vmin, vmax = _resolve_color_limits(
            color_min=color_min,
            color_max=color_max,
            auto_min=color_summary["auto_min"],
            auto_max=color_summary["auto_max"],
        )
        y_window = _resolve_y_axis_window(
            freq_plot=freq_plot,
            y_to_hz=plot_axes["y_to_hz"],
            y_unit=plot_axes["y_unit"],
            y_axis_scale=y_axis_scale,
            y_axis_min_hz=y_axis_min_hz,
            y_axis_max_hz=y_axis_max_hz,
        )

        if y_axis_scale == "log":
            valid_freq_mask = freq_plot > 0
            if not np.any(valid_freq_mask):
                ax.imshow(
                    psd,
                    extent=[time_plot[0], time_plot[-1], freq_plot[0], freq_plot[-1]],
                    aspect="auto",
                    origin="lower",
                    cmap=cmap,
                    vmin=vmin,
                    vmax=vmax,
                )
            else:
                freq_for_plot = freq_plot[valid_freq_mask]
                psd_for_plot = psd[valid_freq_mask, :]
                min_freq = float(freq_for_plot[0])
                max_freq = float(freq_for_plot[-1])
                ax.imshow(
                    psd_for_plot,
                    extent=[time_plot[0], time_plot[-1], min_freq, max_freq],
                    aspect="auto",
                    origin="lower",
                    cmap=cmap,
                    vmin=vmin,
                    vmax=vmax,
                )
                ax.set_yscale("log")
                ax.set_ylim(y_window["display_min_plot"], y_window["display_max_plot"])
        else:
            extent = [
                time_plot[0] if len(time_plot) > 0 else 0,
                time_plot[-1] if len(time_plot) > 0 else 1,
                freq_plot[0] if len(freq_plot) > 0 else 0,
                freq_plot[-1] if len(freq_plot) > 0 else 1,
            ]
            ax.imshow(
                psd,
                extent=extent,
                aspect="auto",
                origin="lower",
                cmap=cmap,
                vmin=vmin,
                vmax=vmax,
            )
            ax.set_ylim(y_window["display_min_plot"], y_window["display_max_plot"])

        ax.axis("off")
        ax.set_position([0, 0, 1, 1])

        buf = BytesIO()
        fig.savefig(
            buf,
            format="png",
            # The axes already occupy the full canvas. Tight bounding boxes
            # trigger a second render without changing the resulting pixels.
            pad_inches=0,
            facecolor="none",
            edgecolor="none",
            dpi=GRID_IMAGE_DPI,
        )
    return shrink_png(buf.getvalue())


def _build_modal_heatmap_transport(
    psd: np.ndarray,
    zmin: float,
    zmax: float,
    transport_mode: str,
) -> Tuple[np.ndarray, float, float, Dict[str, Any]]:
    mode = _normalize_modal_transport_mode(transport_mode)
    if mode == MODAL_TRANSPORT_UINT16:
        max_level = np.iinfo(np.uint16).max
        span = max(1e-9, float(zmax) - float(zmin))
        normalized = (np.asarray(psd, dtype=np.float32) - float(zmin)) / span
        normalized = np.nan_to_num(normalized, nan=0.0, posinf=1.0, neginf=0.0)
        normalized = np.clip(normalized, 0.0, 1.0)
        quantized = np.rint(normalized * max_level).astype(np.uint16)
        tickvals = np.linspace(0, max_level, num=6, dtype=np.float32)
        ticktext = [
            f"{(float(zmin) + (float(val) / max_level) * span):.1f}"
            for val in tickvals
        ]
        return (
            quantized,
            0.0,
            float(max_level),
            {
                "title": "dB/Hz",
                "tickvals": tickvals,
                "ticktext": ticktext,
            },
        )
    if mode == MODAL_TRANSPORT_FLOAT32:
        return np.asarray(psd, dtype=np.float32), float(zmin), float(zmax), {"title": "dB/Hz"}
    return np.asarray(psd), float(zmin), float(zmax), {"title": "dB/Hz"}

def _image_file_to_data_uri(image_path: str) -> Optional[str]:
    if not image_path:
        return None
    ext = os.path.splitext(image_path)[1].lower()
    if ext not in SPECTROGRAM_IMAGE_EXTENSIONS or not os.path.exists(image_path):
        return None

    mime_type = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }.get(ext, "application/octet-stream")
    with open(image_path, "rb") as handle:
        encoded = base64.b64encode(handle.read()).decode("utf-8")
    return f"data:{mime_type};base64,{encoded}"


def _parse_datetime(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _parse_compact_utc_datetime(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    text = str(value).strip()
    match = re.fullmatch(r"(\d{8})T(\d{6})(\.\d+)?Z", text)
    if not match:
        return None
    date_part, time_part, fraction = match.groups()
    iso_text = (
        f"{date_part[:4]}-{date_part[4:6]}-{date_part[6:8]}"
        f"T{time_part[:2]}:{time_part[2:4]}:{time_part[4:6]}"
        f"{fraction or ''}+00:00"
    )
    try:
        return datetime.fromisoformat(iso_text)
    except ValueError:
        return None


def _duration_from_filename_time_range(path_or_id: Any) -> Optional[float]:
    if path_or_id in (None, ""):
        return None
    match = SPECTROGRAM_FILENAME_TIME_RANGE_RE.search(os.path.basename(str(path_or_id)))
    if not match:
        return None
    start = _parse_compact_utc_datetime(match.group("start"))
    end = _parse_compact_utc_datetime(match.group("end"))
    if start is None or end is None:
        return None
    duration = (end - start).total_seconds()
    if duration <= 0:
        return None
    return float(duration)


def _resolve_item_duration_seconds(item: Optional[Dict[str, Any]]) -> Optional[float]:
    if not isinstance(item, dict):
        return None

    for key in ("duration_s", "duration_sec", "duration_seconds", "duration"):
        duration = _optional_float(item.get(key))
        if duration is not None and np.isfinite(duration) and duration > 0:
            return float(duration)

    time_pairs = (
        ("t0", "t1"),
        ("start", "end"),
        ("start_time", "end_time"),
        ("audio_start_time", "audio_end_time"),
    )
    for start_key, end_key in time_pairs:
        start = _parse_datetime(item.get(start_key))
        end = _parse_datetime(item.get(end_key))
        if start is None or end is None:
            continue
        duration = (end - start).total_seconds()
        if duration > 0:
            return float(duration)

    for key in ("spectrogram_path", "item_id", "filename"):
        duration = _duration_from_filename_time_range(item.get(key))
        if duration is not None:
            return duration

    return None


def create_image_file_figure(
    image_path: Optional[str],
    *,
    x_max_seconds: Optional[float] = None,
) -> Optional[go.Figure]:
    """Create a modal-safe Plotly figure from an existing spectrogram image file."""
    data_uri = _image_file_to_data_uri(image_path or "")
    if data_uri is None:
        return None

    x_max = float(x_max_seconds) if x_max_seconds and x_max_seconds > 0 else 1.0
    y_min = 0.0
    y_max = 1.0
    image_path_abs = os.path.abspath(image_path or "")
    try:
        stat = os.stat(image_path_abs)
        revision = f"{image_path_abs}|{stat.st_size}|{stat.st_mtime_ns}"
    except OSError:
        revision = image_path_abs

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=[0.0, x_max],
            y=[y_min, y_max],
            mode="markers",
            marker=dict(opacity=0.0, size=1),
            hoverinfo="skip",
            showlegend=False,
        )
    )
    fig.add_layout_image(
        dict(
            source=data_uri,
            xref="x",
            yref="y",
            x=0.0,
            y=y_max,
            sizex=x_max,
            sizey=y_max - y_min,
            sizing="stretch",
            opacity=1.0,
            layer="below",
        )
    )
    fig.add_shape(
        type="line",
        x0=0,
        x1=0,
        y0=0,
        y1=1,
        yref="paper",
        editable=False,
        name="playback-marker",
        line=dict(color="rgba(255, 0, 0, 0)", width=2, dash="solid"),
    )
    fig.update_layout(
        title=dict(text=""),
        xaxis=dict(
            title="Time (seconds)" if x_max != 1.0 else "Image x",
            range=[0.0, x_max],
            showgrid=False,
            zeroline=False,
            tickformat=".2f",
        ),
        yaxis=dict(
            title="Image y",
            range=[y_min, y_max],
            showgrid=False,
            zeroline=False,
        ),
        margin=dict(l=40, r=20, t=20, b=40),
        # No fixed height: the plot fills #modal-image-graph, whose CSS height
        # shrinks on short screens (a fixed 500px cut off the time axis).
        dragmode="pan",
        clickmode="event+select",
        template="plotly_white",
        meta={
            "x_to_seconds": 1.0,
            "y_to_hz": 1.0,
            "x_min": 0.0,
            "x_max": x_max,
            "y_min": y_min,
            "y_max": y_max,
            "data_y_min_hz": y_min,
            "data_y_max_hz": y_max,
            "positive_y_min_hz": 0.001,
            "display_y_min_hz": y_min,
            "display_y_max_hz": y_max,
            "auto_color_min": 0.0,
            "auto_color_max": 1.0,
            "data_color_min": 0.0,
            "data_color_max": 1.0,
            "display_color_min": 0.0,
            "display_color_max": 1.0,
            "x_unit": "seconds" if x_max != 1.0 else "image",
            "y_unit": "image",
            "transport_mode": "image_file",
            "render_source": "image_file",
            "render_reason": "",
        },
        uirevision=revision,
    )
    fig.add_annotation(
        name="__spectrogram_source__",
        xref="paper",
        yref="paper",
        x=0.01,
        y=0.99,
        xanchor="left",
        yanchor="top",
        showarrow=False,
        text="Source: existing image file",
        font=dict(size=11, color="#8b949e"),
        bgcolor="rgba(0,0,0,0.25)",
        bordercolor="rgba(120,120,120,0.4)",
        borderwidth=1,
        borderpad=4,
    )
    return fig


def _modal_raster_tile_url(
    base_url: str,
    row_start: int,
    row_end: int,
    column_start: int,
    column_end: int,
    zmin: float,
    zmax: float,
) -> str:
    separator = "&" if "?" in str(base_url) else "?"
    return (
        f"{base_url}{separator}tile_r0={row_start}&tile_r1={row_end}"
        f"&tile_c0={column_start}&tile_c1={column_end}"
        f"&tile_zmin={zmin:.9g}&tile_zmax={zmax:.9g}"
    )


def _modal_raster_axis_edges(values: np.ndarray, start: int, end: int) -> Tuple[float, float]:
    axis = np.asarray(values, dtype=np.float64)
    if axis.size == 0:
        return 0.0, 1.0
    lower = float(axis[0]) if start <= 0 else float((axis[start - 1] + axis[start]) / 2.0)
    upper = (
        float(axis[-1])
        if end >= axis.size
        else float((axis[end - 1] + axis[end]) / 2.0)
    )
    if upper <= lower:
        upper = lower + 1e-9
    return lower, upper


def _modal_page_tile_columns(time_plot: np.ndarray, columns: int, tile_x_span: Any) -> list:
    """Column ranges covering ``tile_x_span`` plot units each (one range when short)."""
    span = _optional_float(tile_x_span)
    times = np.asarray(time_plot, dtype=np.float64)
    if not span or span <= 0 or columns < 2 or times.size != columns:
        return [(0, columns)]
    total = float(times[-1] - times[0])
    if total <= span * MODAL_PAGE_TOLERANCE:
        return [(0, columns)]
    starts = [
        int(np.searchsorted(times, times[0] + index * span, side="left"))
        for index in range(int(np.ceil(total / span)))
    ]
    bounds = [start for start in starts if start < columns] + [columns]
    # A column of overlap hides seams between neighbouring tiles.
    return [
        (max(0, bounds[index] - 1), bounds[index + 1])
        for index in range(len(bounds) - 1)
        if bounds[index + 1] > bounds[index]
    ]


def _modal_raster_tiles(
    image_source: str,
    time_plot: np.ndarray,
    freq_plot: np.ndarray,
    matrix_shape: Tuple[int, int],
    zmin: float,
    zmax: float,
    target_width: Any = None,
    target_height: Any = None,
    tile_x_span: Any = None,
) -> list:
    rows, columns = matrix_shape
    bounded_width = _bounded_modal_pixel_dimension(target_width)
    bounded_height = _bounded_modal_pixel_dimension(target_height)
    if bounded_width is not None or bounded_height is not None:
        # Capped to the browser's size: one image, or on long clips one per
        # page-sized stretch of time so a page is as sharp as a short clip.
        column_ranges = _modal_page_tile_columns(time_plot, columns, tile_x_span)
        y_bottom, y_top = _modal_raster_axis_edges(freq_plot, 0, rows)
        tiles = []
        for column_start, column_end in column_ranges:
            x_left, x_right = _modal_raster_axis_edges(time_plot, column_start, column_end)
            tiles.append(
                {
                    "source": (
                        image_source
                        if len(column_ranges) == 1
                        else _modal_raster_tile_url(
                            image_source, 0, rows, column_start, column_end, zmin, zmax
                        )
                    ),
                    "row_start": 0,
                    "row_end": rows,
                    "column_start": column_start,
                    "column_end": column_end,
                    "x_left": x_left,
                    "x_right": x_right,
                    "y_bottom": y_bottom,
                    "y_top": y_top,
                }
            )
        return tiles
    tile_size = max(1, int(MODAL_RASTER_TILE_MAX_DIMENSION))
    tiled = rows > tile_size or columns > tile_size
    overlap = min(
        max(0, int(MODAL_RASTER_TILE_OVERLAP_CELLS)),
        max(1, tile_size // 16),
        max(0, tile_size - 1),
    ) if tiled else 0
    core_tile_size = max(1, tile_size - overlap)
    tiles = []
    for core_row_start in range(0, rows, core_tile_size):
        row_start = max(0, core_row_start - overlap)
        row_end = min(rows, core_row_start + core_tile_size)
        y_bottom, y_top = _modal_raster_axis_edges(freq_plot, row_start, row_end)
        for core_column_start in range(0, columns, core_tile_size):
            column_start = max(0, core_column_start - overlap)
            column_end = min(columns, core_column_start + core_tile_size)
            x_left, x_right = _modal_raster_axis_edges(time_plot, column_start, column_end)
            source = (
                _modal_raster_tile_url(
                    image_source,
                    row_start,
                    row_end,
                    column_start,
                    column_end,
                    zmin,
                    zmax,
                )
                if tiled
                else image_source
            )
            tiles.append(
                {
                    "source": source,
                    "row_start": row_start,
                    "row_end": row_end,
                    "column_start": column_start,
                    "column_end": column_end,
                    "x_left": x_left,
                    "x_right": x_right,
                    "y_bottom": y_bottom,
                    "y_top": y_top,
                }
            )
    return tiles


def modal_image_sources(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    image_source: str,
    *,
    tile_seconds: Optional[float],
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
    max_width: Any = None,
    max_height: Any = None,
    transport_mode: str = MODAL_TRANSPORT_FLOAT32,
) -> list:
    """The image URLs ``create_spectrogram_figure`` will show this clip with."""
    header = resolve_item_spectrogram_header(
        item, cfg, y_axis_min_hz=y_axis_min_hz, y_axis_max_hz=y_axis_max_hz
    )
    if header is None:
        return []
    plot_axes = _prepare_spectrogram_plot_axes(header)
    time_plot = plot_axes["time_plot"]
    if _normalize_modal_transport_mode(transport_mode) != MODAL_TRANSPORT_FLOAT64:
        time_plot = np.asarray(time_plot, dtype=np.float32)
    summary = _spectrogram_color_summary(header)
    zmin, zmax = _resolve_color_limits(
        color_min=color_min,
        color_max=color_max,
        auto_min=summary["auto_min"],
        auto_max=summary["auto_max"],
    )
    return [
        tile["source"]
        for tile in _modal_raster_tiles(
            image_source,
            np.asarray(time_plot, dtype=np.float64),
            np.asarray(plot_axes["freq_plot"], dtype=np.float64),
            tuple(header["psd"].shape),
            zmin,
            zmax,
            target_width=max_width,
            target_height=max_height,
            tile_x_span=tile_seconds / plot_axes["x_to_seconds"] if tile_seconds else None,
        )
    ]


def create_spectrogram_figure(
    spectrogram_data,
    colormap_value,
    y_axis_scale="linear",
    *,
    cfg: Optional[Dict[str, Any]] = None,
    transport_mode: Optional[str] = None,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
    image_source: Optional[str] = None,
    image_target_width: Any = None,
    image_target_height: Any = None,
    ui_revision_key: Any = None,
):
    if spectrogram_data is None:
        return go.Figure()

    plot_axes = _prepare_spectrogram_plot_axes(spectrogram_data)
    psd = plot_axes["psd"]
    time_plot = plot_axes["time_plot"]
    x_label = plot_axes["x_label"]
    x_to_seconds = plot_axes["x_to_seconds"]
    freq_plot = np.asarray(plot_axes["freq_plot"], dtype=np.float64)
    y_unit = plot_axes["y_unit"]
    y_to_hz = plot_axes["y_to_hz"]
    resolved_transport_mode = _normalize_modal_transport_mode(
        transport_mode if transport_mode is not None else get_modal_transport_mode(cfg)
    )

    axis_dtype = np.float32 if resolved_transport_mode in {MODAL_TRANSPORT_FLOAT32, MODAL_TRANSPORT_UINT16} else None
    if axis_dtype is not None:
        time_plot = np.asarray(time_plot, dtype=axis_dtype)
        freq_plot = np.asarray(freq_plot, dtype=axis_dtype)
    else:
        time_plot = np.asarray(time_plot)
        freq_plot = np.asarray(freq_plot)

    color_summary = _spectrogram_color_summary(spectrogram_data)
    zmin, zmax = _resolve_color_limits(
        color_min=color_min,
        color_max=color_max,
        auto_min=color_summary["auto_min"],
        auto_max=color_summary["auto_max"],
    )

    if colormap_value == "hydrophone":
        cmap_array = colmap_hyd_py(36, 3)
        colorscale = [[i / (len(cmap_array) - 1),
                       f"rgb({int(r*255)},{int(g*255)},{int(b*255)})"]
                      for i, (r, g, b) in enumerate(cmap_array)]
    else:
        colorscale = "Viridis"
        cmap_array = np.asarray(
            matplotlib.colormaps["viridis"](np.linspace(0.0, 1.0, 256)),
            dtype=np.float64,
        )[:, :3]

    raster_palette = [
        [int(round(float(channel) * 255.0)) for channel in color]
        for color in np.asarray(cmap_array)
    ]

    y_window = _resolve_y_axis_window(
        freq_plot=np.asarray(freq_plot, dtype=np.float64),
        y_to_hz=y_to_hz,
        y_unit=y_unit,
        y_axis_scale=y_axis_scale,
        y_axis_min_hz=y_axis_min_hz,
        y_axis_max_hz=y_axis_max_hz,
    )
    if y_axis_scale == "log":
        y_axis_type = "log"
        y_axis_title = f"Frequency ({y_unit}) - Log Scale"
        positive_floor = y_window["display_min_plot"]
        freq_plot = np.maximum(freq_plot, positive_floor)
        y_axis_range = [
            float(np.log10(y_window["display_min_plot"])),
            float(np.log10(y_window["display_max_plot"])),
        ]
    else:
        y_axis_type = "linear"
        y_axis_title = f"Frequency ({y_unit})"
        y_axis_range = [y_window["display_min_plot"], y_window["display_max_plot"]]

    if len(time_plot):
        image_x_min = float(np.min(time_plot))
        image_x_max = float(np.max(time_plot))
    else:
        image_x_min = 0.0
        image_x_max = 1.0
    if plot_axes["clip_time"]:
        # The whole clip: each frame covers half a window either side of its
        # centre, so the image (frame centres) leaves that much at each end.
        x_min = 0.0
        x_max = image_x_max + max(0.0, image_x_min)
        x_origin_seconds = 0.0
    else:
        x_min, x_max = image_x_min, image_x_max
        # x = 0 is the first frame; other ranges are placed against this.
        raw_time = np.asarray(spectrogram_data.get("time", []), dtype=np.float64)
        x_origin_seconds = (
            float(raw_time[0])
            if raw_time.size and x_to_seconds == 1.0 and np.isfinite(raw_time[0]) and raw_time[0] <= 1000
            else None
        )
    image_y_min = float(np.min(freq_plot)) if len(freq_plot) else 0.0
    image_y_max = float(np.max(freq_plot)) if len(freq_plot) else 1.0

    # Long clips open on their first page (modal_paging.js moves between pages).
    page_seconds = get_modal_page_seconds(cfg)
    page_seconds_options = modal_page_seconds_options(page_seconds)
    page_windows = modal_page_windows(
        x_min, x_max, page_seconds / x_to_seconds if page_seconds else None
    )
    initial_x_range = list(page_windows[0]) if len(page_windows) > 1 else [x_min, x_max]
    tile_seconds = modal_tile_seconds(cfg)
    tile_x_span = tile_seconds / x_to_seconds if tile_seconds else None

    fig = go.Figure()
    raster_tiles = []
    if image_source:
        # Plotly retains ownership of axes, zoom, playback, and annotation
        # overlays while the PNG is capped to useful browser pixel density.
        fig.add_trace(
            go.Heatmap(
                z=[[zmin, zmax]],
                x=[x_min, x_max],
                y=[image_y_min],
                colorscale=colorscale,
                zmin=zmin,
                zmax=zmax,
                colorbar={"title": "dB/Hz"},
                opacity=0.0,
                hoverinfo="skip",
                showscale=True,
            )
        )
        raster_tiles = _modal_raster_tiles(
            image_source,
            np.asarray(time_plot, dtype=np.float64),
            np.asarray(freq_plot, dtype=np.float64),
            (int(psd.shape[0]), int(psd.shape[1])),
            zmin,
            zmax,
            target_width=image_target_width,
            target_height=image_target_height,
            tile_x_span=tile_x_span,
        )
        for tile in raster_tiles:
            fig.add_layout_image(
                dict(
                    source=tile["source"],
                    xref="x",
                    yref="y",
                    x=tile["x_left"],
                    y=tile["y_top"],
                    sizex=max(1e-9, tile["x_right"] - tile["x_left"]),
                    sizey=max(1e-9, tile["y_top"] - tile["y_bottom"]),
                    sizing="stretch",
                    opacity=1.0,
                    layer="below",
                )
            )
    else:
        heatmap_z, heatmap_zmin, heatmap_zmax, colorbar = _build_modal_heatmap_transport(
            psd,
            zmin,
            zmax,
            resolved_transport_mode,
        )
        fig.add_trace(go.Heatmap(
            z=heatmap_z,
            x=time_plot,
            y=freq_plot,
            colorscale=colorscale,
            zmin=heatmap_zmin,
            zmax=heatmap_zmax,
            colorbar=colorbar,
        ))

    # Add invisible playback position marker (will be controlled via JavaScript)
    fig.add_shape(
        type="line",
        x0=0, x1=0,
        y0=0, y1=1,
        yref="paper",
        editable=False,
        name="playback-marker",
        line=dict(
            color="rgba(255, 0, 0, 0)",
            width=2,
            dash="solid"
        )
    )
    
    render_source = str(spectrogram_data.get("_render_source", "existing")) if isinstance(spectrogram_data, dict) else "existing"
    render_reason = str(spectrogram_data.get("_render_reason", "")) if isinstance(spectrogram_data, dict) else ""
    source_label = {
        "existing": "Source: existing spectrogram",
        "audio_generated": "Source: generated from audio",
        "audio_fallback": "Source: generated from audio (fallback)",
        "existing_fallback": "Source: existing spectrogram (fallback)",
    }.get(render_source, f"Source: {render_source}")
    if render_reason:
        source_label = f"{source_label} [{render_reason}]"
    if spectrogram_data.get("_frequency_limited_by_nyquist"):
        source_label += f" | Nyquist limit: {spectrogram_data.get('_source_nyquist_hz'):g} Hz"

    y_min = float(y_window["display_min_plot"])
    y_max = float(y_window["display_max_plot"])
    figure_transport = "full_resolution_lossless_png" if image_source else resolved_transport_mode
    render_signature = (
        f"{str(ui_revision_key or '')}|{render_source}|{render_reason}|{figure_transport}|"
        f"{x_min:.6f}|{x_max:.6f}|{y_min:.6f}|{y_max:.6f}|"
        f"{zmin:.6f}|{zmax:.6f}|{psd.shape[0]}x{psd.shape[1]}"
    )

    fig.update_layout(
        title=dict(text=""),
        xaxis=dict(
            title=x_label,
            showgrid=False,
            tickformat=".2f",
            range=initial_x_range if image_source or len(page_windows) > 1 else None,
        ),
        yaxis=dict(title=y_axis_title, showgrid=False, type=y_axis_type, range=y_axis_range),
        margin=dict(l=40, r=20, t=20, b=40),
        # No fixed height: the plot fills #modal-image-graph (see create_image_file_figure).
        dragmode="pan",
        clickmode="event+select",
        template="plotly_white",
        # Needed to convert drawn/edited plot coordinates back to schema units.
        meta={
            "x_to_seconds": x_to_seconds,
            "y_to_hz": y_to_hz,
            "x_min": x_min,
            "x_max": x_max,
            "y_min": y_min,
            "y_max": y_max,
            "data_y_min_hz": y_window["data_min_hz"],
            "data_y_max_hz": y_window["data_max_hz"],
            "positive_y_min_hz": y_window["positive_min_hz"],
            "display_y_min_hz": y_window["display_min_hz"],
            "display_y_max_hz": y_window["display_max_hz"],
            "auto_color_min": color_summary["auto_min"],
            "auto_color_max": color_summary["auto_max"],
            "data_color_min": color_summary["data_min"],
            "data_color_max": color_summary["data_max"],
            "display_color_min": zmin,
            "display_color_max": zmax,
            "x_unit": "minutes" if x_to_seconds == 60.0 else "seconds",
            "y_unit": y_unit,
            "transport_mode": figure_transport,
            "source_matrix_shape": [int(psd.shape[0]), int(psd.shape[1])],
            "rendered_image_shape": [
                min(
                    int(psd.shape[0]),
                    _bounded_modal_pixel_dimension(image_target_height) or int(psd.shape[0]),
                ),
                min(
                    int(psd.shape[1]),
                    _bounded_modal_pixel_dimension(image_target_width) or int(psd.shape[1]),
                ),
            ] if image_source else None,
            "modal_data_url": (
                image_source.replace("/modal-image/", "/modal-data/", 1)
                if image_source
                else None
            ),
            "modal_image_url": image_source if image_source else None,
            "raster_palette": raster_palette if image_source else None,
            "raster_palette_mode": "listed" if image_source else None,
            "raster_tiles": [
                {
                    "row_start": tile["row_start"],
                    "row_end": tile["row_end"],
                    "column_start": tile["column_start"],
                    "column_end": tile["column_end"],
                }
                for tile in raster_tiles
            ] if image_source else None,
            "render_source": render_source,
            "render_reason": render_reason,
            "page_seconds": page_seconds,
            "page_seconds_options": page_seconds_options,
            "x_origin_seconds": x_origin_seconds,
            # Where the raster sits on the axis (zoom crops map columns to it).
            "image_x_min": image_x_min,
            "image_x_max": image_x_max,
        },
        uirevision=render_signature,
    )

    fig.add_annotation(
        name="__spectrogram_source__",
        xref="paper",
        yref="paper",
        x=0.01,
        y=0.99,
        xanchor="left",
        yanchor="top",
        showarrow=False,
        text=source_label,
        font=dict(size=11, color="#8b949e"),
        bgcolor="rgba(0,0,0,0.25)",
        bordercolor="rgba(120,120,120,0.4)",
        borderwidth=1,
        borderpad=4,
    )

    return fig


def create_item_spectrogram_figure(
    item: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]],
    colormap_value,
    y_axis_scale="linear",
    *,
    transport_mode: Optional[str] = None,
    y_axis_min_hz: Any = None,
    y_axis_max_hz: Any = None,
    color_min: Any = None,
    color_max: Any = None,
    image_source: Optional[str] = None,
    image_target_width: Any = None,
    image_target_height: Any = None,
) -> Tuple[go.Figure, Optional[Dict[str, np.ndarray]]]:
    item_revision_key = ""
    if isinstance(item, dict):
        item_revision_key = next(
            (
                str(item.get(key))
                for key in ("item_id", "mat_path", "spectrogram_path", "audio_path")
                if item.get(key)
            ),
            "",
        )
    display_y_min_hz, display_y_max_hz = resolve_item_display_frequency_limits(
        item,
        cfg,
        custom_freq_min_hz=y_axis_min_hz,
        custom_freq_max_hz=y_axis_max_hz,
    )
    # With the levels in images of their own, the figure needs only the axes.
    resolve = resolve_item_spectrogram_header if image_source else resolve_item_spectrogram
    spectrogram = resolve(
        item,
        cfg,
        y_axis_min_hz=display_y_min_hz,
        y_axis_max_hz=display_y_max_hz,
    )
    if spectrogram is not None:
        return (
            create_spectrogram_figure(
                spectrogram,
                colormap_value,
                y_axis_scale,
                cfg=cfg,
                transport_mode=transport_mode,
                y_axis_min_hz=display_y_min_hz,
                y_axis_max_hz=display_y_max_hz,
                color_min=color_min,
                color_max=color_max,
                image_source=image_source,
                image_target_width=image_target_width,
                image_target_height=image_target_height,
                ui_revision_key=item_revision_key,
            ),
            spectrogram,
        )

    image_path = item.get("spectrogram_path") if isinstance(item, dict) else None
    image_fig = create_image_file_figure(
        image_path,
        x_max_seconds=_resolve_item_duration_seconds(item),
    )
    if image_fig is not None:
        return image_fig, None

    return create_spectrogram_figure(None, colormap_value, y_axis_scale, cfg=cfg), None
