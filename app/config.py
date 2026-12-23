import argparse
import math
import os
from typing import Any, Dict, Optional

import yaml

from app.defaults import (
    DEFAULT_AUDIO_MP3_BITRATE,
    DEFAULT_AUDIO_CACHE_MAX_AGE,
    DEFAULT_AUDIO_LEGACY_FILENAME_ROUTE,
    DEFAULT_AUDIO_TRANSPORT,
    DEFAULT_AUDIO_STALE_IF_ERROR,
    DEFAULT_AUDIO_STALE_WHILE_REVALIDATE,
    DEFAULT_CACHE_MAX_SIZE,
    DEFAULT_CACHE_MEMORY_MB,
    DEFAULT_ITEMS_PER_PAGE,
    DEFAULT_MODAL_PAGE_SECONDS,
)
from app.services.bbox_tags import load_bbox_tag_options
from app.services.spectrogram_grid import normalize_spectrogram_grid
from app.utils.audio_transport import AUDIO_TRANSPORTS
from app.utils.audio_transport import DEFAULT_AUDIO_CACHE_DIR
from app.utils.audio_transport import DEFAULT_AUDIO_FLAC_SAMPLE_RATE
from app.utils.audio_transport import normalize_audio_transport
from app.utils.audio_transport import normalize_flac_sample_rate
from app.utils.render_disk_cache import DEFAULT_RENDER_CACHE_DIR, DEFAULT_RENDER_CACHE_MB


def get_repo_root() -> str:
    """Find repository root by walking up until README.md or .git is found."""
    current_dir = os.path.dirname(os.path.abspath(__file__))
    while current_dir != os.path.dirname(current_dir):
        if any(os.path.exists(os.path.join(current_dir, marker)) for marker in [".git", "README.md"]):
            return current_dir
        current_dir = os.path.dirname(current_dir)
    return os.getcwd()


def resolve_path(path: str, repo_root: str) -> str:
    if not path:
        return path
    if os.path.isabs(path):
        return path
    return os.path.join(repo_root, path)


def _coerce_non_negative_int(value: Any, default: int) -> int:
    try:
        if value is None or value == "":
            return int(default)
        return max(0, int(value))
    except (TypeError, ValueError):
        return int(default)


def _annotation_times_config(section: Any) -> Dict[str, Any]:
    """``legacy_window_s``: the FFT window a dashboard's older rounds were drawn
    with. Pinned, it keeps those boxes in place if the window changes later."""
    section = section if isinstance(section, dict) else {}
    try:
        window = float(section.get("legacy_window_s"))
    except (TypeError, ValueError):
        window = None
    return {"legacy_window_s": window if window is not None and 0 < window <= 30 else None}


def _default_contrast(display_cfg: Any) -> Dict[str, Optional[float]]:
    """``colorbar_min`` / ``colorbar_max`` (dB/Hz): the contrast spectrograms
    open with, and that the page's reset returns to (display_range_callbacks.py).
    Both or neither, lower below upper; otherwise contrast is automatic."""
    display_cfg = display_cfg if isinstance(display_cfg, dict) else {}
    try:
        lower = float(display_cfg.get("colorbar_min"))
        upper = float(display_cfg.get("colorbar_max"))
    except (TypeError, ValueError):
        return {"colorbar_min": None, "colorbar_max": None}
    if not (math.isfinite(lower) and math.isfinite(upper) and lower < upper):
        return {"colorbar_min": None, "colorbar_max": None}
    return {"colorbar_min": lower, "colorbar_max": upper}


def _auto_contrast_config(display_cfg: Any) -> Dict[str, Any]:
    """``auto_contrast`` (display): how automatic contrast is chosen
    (app/utils/image_processing.py). ``mode: background`` runs each
    spectrogram's colour scale from ``below_db`` under its median level to
    ``above_db`` over it (defaults 3 and 12); anything else keeps the 2nd to
    98th percentile. ``auto_contrast: background`` is short for the defaults."""
    section = display_cfg.get("auto_contrast") if isinstance(display_cfg, dict) else None
    if isinstance(section, str):
        section = {"mode": section}
    section = section if isinstance(section, dict) else {}

    def decibels(key, default):
        try:
            value = float(section.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if math.isfinite(value) and 0 <= value <= 60 else default

    mode = "background" if str(section.get("mode", "")).strip().lower() == "background" else "percentile"
    return {"mode": mode, "below_db": decibels("below_db", 3.0), "above_db": decibels("above_db", 12.0)}


def _display_processing_config(display_cfg: Any) -> Dict[str, Any]:
    """``equalize_frequencies`` (true/false) and ``shrink`` (``average`` or
    ``peak``) (display): how spectrograms are prepared for display
    (app/utils/image_processing.py). Equalizing shows each frequency row
    against its own background level; ``shrink: peak`` keeps each screen
    pixel's loudest frame when a clip has more frames than pixels, so short
    clicks stay visible. Both are off unless set."""
    display_cfg = display_cfg if isinstance(display_cfg, dict) else {}
    equalize = display_cfg.get("equalize_frequencies", False)
    if isinstance(equalize, str):
        equalize = equalize.strip().lower() in {"1", "true", "yes", "on"}
    shrink = str(display_cfg.get("shrink") or "").strip().lower()
    return {"equalize_frequencies": equalize is True, "shrink": "peak" if shrink == "peak" else "average"}


def _box_checks_config(section: Any) -> Optional[Dict[str, Any]]:
    """Checks that flag boxes to fix in the box list (bbox_list.js), for a
    dashboard of boxes to correct. Off unless the config has this section.

    - ``max_box_seconds``: longer boxes are flagged to tighten.
    - ``detector_window_seconds``: longer boxes get a stronger message.
    - ``tag_bands_hz``: ``{tag: [low, high]}``; a box with the tag must reach into the band.
    - ``label``: only boxes of this label are checked (every box if unset).
    """
    if not isinstance(section, dict) or section.get("enabled") is False:
        return None

    def positive(key):
        try:
            value = float(section.get(key))
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    bands = {}
    raw_bands = section.get("tag_bands_hz")
    for tag, band in (raw_bands.items() if isinstance(raw_bands, dict) else []):
        try:
            low, high = float(band[0]), float(band[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if 0 <= low < high:
            bands[str(tag)] = [low, high]
    label = section.get("label")
    return {
        "label": label.strip() if isinstance(label, str) and label.strip() else None,
        "max_box_seconds": positive("max_box_seconds"),
        "detector_window_seconds": positive("detector_window_seconds"),
        "tag_bands_hz": bands,
    }


def _score_track_config(section: Any, repo_root: str) -> Optional[Dict[str, Any]]:
    """A detector's score along each clip, drawn as a strip under the main
    spectrogram (app/services/score_tracks.py). Off unless the config names a
    file.

    - ``file``: the score file, by item id (relative paths start at the app folder).
    - ``label``: the strip's title (the file's own label if unset).
    - ``threshold``: a dashed line at this score (0 to 1), if set.
    """
    if not isinstance(section, dict) or section.get("enabled") is False:
        return None
    path = section.get("file")
    if not isinstance(path, str) or not path.strip():
        return None
    label = section.get("label")
    try:
        threshold = float(section.get("threshold"))
    except (TypeError, ValueError):
        threshold = None
    return {
        "file": resolve_path(path.strip(), repo_root),
        "label": label.strip() if isinstance(label, str) and label.strip() else None,
        "threshold": threshold if threshold is not None and 0 < threshold < 1 else None,
    }


def _evidence_figures_config(section: Any, repo_root: str) -> Optional[Dict[str, Any]]:
    """A figure per clip beside its labels (app/services/evidence_figures.py).
    Off unless the config names a folder.

    - ``folder``: where ``<item_id>.png`` files live (relative paths start at the app folder).
    """
    if not isinstance(section, dict) or section.get("enabled") is False:
        return None
    folder = section.get("folder")
    if not isinstance(folder, str) or not folder.strip():
        return None
    return {"folder": resolve_path(folder.strip(), repo_root)}


def _coerce_bool(value: Any, default: bool) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    candidate = str(value).strip().lower()
    if candidate in {"1", "true", "yes", "on"}:
        return True
    if candidate in {"0", "false", "no", "off"}:
        return False
    return bool(default)


def _coerce_float(value: Any, default: float, *, minimum: float = None, maximum: float = None) -> float:
    try:
        if value is None or value == "":
            number = float(default)
        else:
            number = float(value)
    except (TypeError, ValueError):
        number = float(default)
    if minimum is not None:
        number = max(float(minimum), number)
    if maximum is not None:
        number = min(float(maximum), number)
    return float(number)


def load_config_file(config_path: str) -> Dict[str, Any]:
    if not config_path:
        return {}

    # If config_path is relative, check repo_root/config
    if not os.path.isabs(config_path):
        repo_root = get_repo_root()
        candidate = os.path.join(repo_root, config_path)
        if os.path.exists(candidate):
            config_path = candidate

    if not os.path.exists(config_path):
        return {}

    with open(config_path, "r") as file:
        return yaml.safe_load(file) or {}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Unified Spectrogram Labeling & Verification App")
    parser.add_argument("--config", type=str, default="config/default.yaml", help="Path to config YAML")
    parser.add_argument("--data-dir", type=str, help="Root data directory to load at startup")
    parser.add_argument("--mode", type=str, choices=["label", "verify", "explore"], help="Initial mode")
    parser.add_argument("--host", type=str, help="Host to bind the web server")
    parser.add_argument("--port", type=int, help="Preferred port for the web server")
    parser.add_argument(
        "--spectrogram-source",
        "--specgen-source",
        dest="spectrogram_source",
        choices=["existing", "audio_generated"],
        help="Default spectrogram rendering source",
    )
    parser.add_argument(
        "--spec-window-duration",
        "--spec-win-dur",
        "--fft-window-sec",
        dest="spec_win_dur",
        type=float,
        help="FFT window duration in seconds for generated spectrograms",
    )
    parser.add_argument(
        "--spec-overlap",
        "--fft-overlap",
        dest="spec_overlap",
        type=float,
        help="FFT window overlap ratio for generated spectrograms, from 0 to 0.99",
    )
    parser.add_argument(
        "--spec-freq-min",
        "--freq-min-hz",
        dest="spec_freq_min",
        type=float,
        help="Minimum frequency in Hz for generated spectrograms",
    )
    parser.add_argument(
        "--spec-freq-max",
        "--freq-max-hz",
        dest="spec_freq_max",
        type=float,
        help="Maximum frequency in Hz for generated spectrograms",
    )

    # Label mode
    parser.add_argument("--label-folder", type=str, help="Folder with MAT spectrograms")
    parser.add_argument("--audio-folder", type=str, help="Folder with audio files")
    parser.add_argument("--output-file", type=str, help="Output labels.json path")

    # Verify mode
    parser.add_argument("--dashboard-root", type=str, help="Hydrophone dashboard root")
    parser.add_argument("--date", type=str, help="Date folder (YYYY-MM-DD)")
    parser.add_argument("--hydrophone", type=str, help="Hydrophone folder")

    # Whale-call predictions
    parser.add_argument("--predictions-json", type=str, help="Predictions JSON path")

    # Display
    parser.add_argument("--items-per-page", type=int, help="Items per page")
    parser.add_argument("--colormap", type=str, choices=["default", "hydrophone"], help="Default colormap")
    parser.add_argument("--y-axis-scale", type=str, choices=["linear", "log"], help="Y axis scale")
    parser.add_argument(
        "--audio-transport",
        type=str,
        choices=list(AUDIO_TRANSPORTS),
        help="Playback transport for audio players",
    )
    parser.add_argument(
        "--audio-mp3-bitrate",
        type=str,
        help="Bitrate to use for cached MP3 playback transport",
    )
    parser.add_argument("--reset-mock", action="store_true", help="Regenerate mock data before launch")

    return parser.parse_args()


def get_config() -> Dict[str, Any]:
    args = parse_args()
    config = load_config_file(args.config)
    repo_root = get_repo_root()
    data_cfg = config.get("data", {}) if isinstance(config.get("data"), dict) else {}

    mode = args.mode or data_cfg.get("mode", "label")

    label_cfg = data_cfg.get("label", {}) if isinstance(data_cfg.get("label"), dict) else {}
    verify_cfg = data_cfg.get("verify", {}) if isinstance(data_cfg.get("verify"), dict) else {}

    label_folder = args.label_folder or label_cfg.get("folder")
    audio_folder = args.audio_folder or label_cfg.get("audio_folder")
    output_file = args.output_file or label_cfg.get("output_file")

    dashboard_root = args.dashboard_root or verify_cfg.get("dashboard_root")
    date_str = args.date or verify_cfg.get("date")
    hydrophone = args.hydrophone or verify_cfg.get("hydrophone")

    predictions_json = args.predictions_json or verify_cfg.get("predictions_json")

    display_cfg = config.get("display", {})
    items_per_page = args.items_per_page or display_cfg.get("items_per_page", DEFAULT_ITEMS_PER_PAGE)
    if args.items_per_page is None and any(key in display_cfg for key in ("grid_rows", "grid_columns")):
        grid = normalize_spectrogram_grid({"display": display_cfg})
        items_per_page = grid["items_per_page"]
    else:
        grid = normalize_spectrogram_grid({"display": {"items_per_page": items_per_page}})
    colormap = args.colormap or display_cfg.get("colormap", "default")
    y_axis_scale = args.y_axis_scale or display_cfg.get("y_axis_scale", "linear")

    cache_cfg = config.get("cache", {})
    cache_max_size = cache_cfg.get("max_size", DEFAULT_CACHE_MAX_SIZE)
    cache_max_memory_mb = _coerce_non_negative_int(
        cache_cfg.get("max_memory_mb", DEFAULT_CACHE_MEMORY_MB), DEFAULT_CACHE_MEMORY_MB
    )
    render_cache_mb = _coerce_non_negative_int(
        cache_cfg.get("render_cache_mb", DEFAULT_RENDER_CACHE_MB), DEFAULT_RENDER_CACHE_MB
    )
    render_cache_dir = resolve_path(
        cache_cfg.get("render_cache_dir") or DEFAULT_RENDER_CACHE_DIR, repo_root
    )
    audio_cfg = config.get("audio", {}) if isinstance(config.get("audio"), dict) else {}
    audio_transport = normalize_audio_transport(
        args.audio_transport or audio_cfg.get("transport", DEFAULT_AUDIO_TRANSPORT)
    )
    audio_mp3_bitrate = str(args.audio_mp3_bitrate or audio_cfg.get("mp3_bitrate", DEFAULT_AUDIO_MP3_BITRATE))
    audio_flac_sample_rate = normalize_flac_sample_rate(
        audio_cfg.get("flac_sample_rate", DEFAULT_AUDIO_FLAC_SAMPLE_RATE)
    )
    audio_cache_dir = resolve_path(audio_cfg.get("cache_dir", DEFAULT_AUDIO_CACHE_DIR), repo_root)
    audio_cache_max_age = _coerce_non_negative_int(
        audio_cfg.get("cache_max_age", DEFAULT_AUDIO_CACHE_MAX_AGE),
        DEFAULT_AUDIO_CACHE_MAX_AGE,
    )
    audio_stale_while_revalidate = _coerce_non_negative_int(
        audio_cfg.get("stale_while_revalidate", DEFAULT_AUDIO_STALE_WHILE_REVALIDATE),
        DEFAULT_AUDIO_STALE_WHILE_REVALIDATE,
    )
    audio_stale_if_error = _coerce_non_negative_int(
        audio_cfg.get("stale_if_error", DEFAULT_AUDIO_STALE_IF_ERROR),
        DEFAULT_AUDIO_STALE_IF_ERROR,
    )
    audio_legacy_filename_route = _coerce_bool(
        audio_cfg.get("legacy_filename_route", DEFAULT_AUDIO_LEGACY_FILENAME_ROUTE),
        DEFAULT_AUDIO_LEGACY_FILENAME_ROUTE,
    )
    spec_render_cfg = config.get("spectrogram_render", {})
    bbox_tags_cfg = config.get("bounding_box_tags", {})

    spec_source = args.spectrogram_source or spec_render_cfg.get("source", "existing")
    if spec_source not in {"existing", "audio_generated"}:
        spec_source = "existing"

    def resolve_optional_path(value: Any) -> Any:
        return resolve_path(value, repo_root) if isinstance(value, str) and value else value

    data_dir = resolve_optional_path(args.data_dir or data_cfg.get("data_dir"))
    data_predictions_file = resolve_optional_path(args.predictions_json or data_cfg.get("predictions_file"))
    data_spectrogram_folder = resolve_optional_path(args.label_folder or data_cfg.get("spectrogram_folder"))
    data_audio_folder = resolve_optional_path(args.audio_folder or data_cfg.get("audio_folder"))
    spec_win_dur = _coerce_float(
        args.spec_win_dur if args.spec_win_dur is not None else spec_render_cfg.get("win_dur_s", 1.0),
        1.0,
        minimum=0.001,
        maximum=30.0,
    )
    spec_overlap = _coerce_float(
        args.spec_overlap if args.spec_overlap is not None else spec_render_cfg.get("overlap", 0.5),
        0.5,
        minimum=0.0,
        maximum=0.99,
    )
    spec_freq_min = _coerce_float(
        args.spec_freq_min if args.spec_freq_min is not None else spec_render_cfg.get("freq_min_hz", 5.0),
        5.0,
        minimum=0.0,
        maximum=200000.0,
    )
    spec_freq_max = _coerce_float(
        args.spec_freq_max if args.spec_freq_max is not None else spec_render_cfg.get("freq_max_hz", 100.0),
        100.0,
        minimum=0.01,
        maximum=200000.0,
    )
    if spec_freq_max <= spec_freq_min:
        spec_freq_max = max(spec_freq_min + 1.0, 100.0)

    normalized_spec_render_cfg = dict(spec_render_cfg)
    normalized_spec_render_cfg.update(
        {
            "source": spec_source,
            "win_dur_s": spec_win_dur,
            "overlap": spec_overlap,
            "freq_min_hz": spec_freq_min,
            "freq_max_hz": spec_freq_max,
        }
    )

    return {
        "mode": mode,
        "reset_mock": args.reset_mock,
        "paths": {
            "repo_root": repo_root,
            "config_path": resolve_path(args.config, repo_root),
        },
        "label": {
            "folder": resolve_path(label_folder, repo_root) if label_folder else None,
            "audio_folder": resolve_path(audio_folder, repo_root) if audio_folder else None,
            "output_file": resolve_path(output_file, repo_root) if output_file else None,
        },
        "verify": {
            "dashboard_root": resolve_path(dashboard_root, repo_root) if dashboard_root else None,
            "date": date_str,
            "hydrophone": hydrophone,
            "predictions_json": resolve_path(predictions_json, repo_root) if predictions_json else None,
        },
        "display": {
            "items_per_page": items_per_page,
            "grid_rows": grid["rows"],
            "grid_columns": grid["columns"],
            "colormap": colormap,
            "y_axis_scale": y_axis_scale,
            "modal_render_mode": display_cfg.get(
                "modal_render_mode",
                "full_resolution_image",
            ),
            "modal_page_seconds": display_cfg.get("modal_page_seconds", DEFAULT_MODAL_PAGE_SECONDS),
            **_default_contrast(display_cfg),
            # How automatic contrast is chosen (percentile or background).
            "auto_contrast": _auto_contrast_config(display_cfg),
            # Frequency equalization and how clips are shrunk to the screen.
            **_display_processing_config(display_cfg),
        },
        "cache": {
            "max_size": cache_max_size,
            "max_memory_mb": cache_max_memory_mb,
            "render_cache_mb": render_cache_mb,
            "render_cache_dir": render_cache_dir,
            "modal_prefetch_enabled": cache_cfg.get("modal_prefetch_enabled", True),
            **{
                name: cache_cfg[name]
                for name in ("prefetch_enabled", "prefetch_pages")
                if cache_cfg.get(name) is not None
            },
        },
        "audio": {
            "transport": audio_transport,
            "mp3_bitrate": audio_mp3_bitrate,
            "flac_sample_rate": audio_flac_sample_rate,
            "cache_dir": audio_cache_dir,
            "cache_max_age": audio_cache_max_age,
            "stale_while_revalidate": audio_stale_while_revalidate,
            "stale_if_error": audio_stale_if_error,
            "legacy_filename_route": audio_legacy_filename_route,
        },
        "spectrogram_render": normalized_spec_render_cfg,
        "bounding_box_tags": load_bbox_tag_options(repo_root, bbox_tags_cfg),
        # The window older rounds' boxes were drawn with (annotation_times.py).
        "annotation_times": _annotation_times_config(config.get("annotation_times")),
        # Boxes to flag for fixing in the box list; None unless turned on.
        "box_checks": _box_checks_config(config.get("box_checks")),
        # A detector's score along each clip, under the main plot; None unless set.
        "score_track": _score_track_config(config.get("score_track"), repo_root),
        # A figure per clip beside its labels; None unless set.
        "evidence_figures": _evidence_figures_config(config.get("evidence_figures"), repo_root),
        "server": {
            "host": args.host,
            "port": args.port,
        },
        "data": {
            "mode": data_cfg.get("mode"),
            "data_dir": data_dir,
            "structure_type": data_cfg.get("structure_type"),
            "predictions_file": data_predictions_file,
            "spectrogram_folder": data_spectrogram_folder,
            "audio_folder": data_audio_folder,
            "predictions_overrides": data_cfg.get("predictions_overrides"),
            "spectrogram_folder_names": data_cfg.get("spectrogram_folder_names", ["spectrograms", "onc_spectrograms", "mat_files"]),
            "audio_folder_names": data_cfg.get("audio_folder_names", ["audio"]),
            "verify": {
                "dashboard_root": resolve_path(dashboard_root, repo_root) if dashboard_root else None,
                "date": date_str,
                "hydrophone": hydrophone,
                "predictions_json": resolve_path(predictions_json, repo_root) if predictions_json else None,
            },
        },
    }
