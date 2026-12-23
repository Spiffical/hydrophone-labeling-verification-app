import base64
import json
import os
from typing import Any, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode

from cachetools import LRUCache

from app.utils.background_render import PRIORITY_NEARBY_CLIP, background_renderer
from app.utils.image_processing import (
    SPECTROGRAM_SOURCE_AUDIO_GENERATED,
    SPECTROGRAM_SOURCE_EXISTING,
    generate_item_image_cached,
    get_effective_item_spectrogram_render_settings,
    get_modal_transport_mode,
    item_image_version,
    modal_image_sources,
    modal_tile_seconds,
    render_item_image,
    render_item_modal_image,
    render_settings_version,
    resolve_item_display_frequency_limits,
)

_file_image_cache = LRUCache(maxsize=256)
MODAL_IMAGE_MIN_WIDTH = 1
MODAL_IMAGE_MIN_HEIGHT = 1
MODAL_IMAGE_MAX_WIDTH = 2560
MODAL_IMAGE_MAX_HEIGHT = 1200


def _urlsafe_b64encode_json(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_item_image_request(token: str) -> Optional[dict]:
    if not token:
        return None
    try:
        padded = token + ("=" * ((4 - (len(token) % 4)) % 4))
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def build_item_image_request_src(
    item: dict,
    *,
    cfg: Optional[dict] = None,
    colormap: str = "default",
    y_axis_scale: str = "linear",
    y_axis_min_hz: Optional[float] = None,
    y_axis_max_hz: Optional[float] = None,
    color_min: Optional[float] = None,
    color_max: Optional[float] = None,
) -> str:
    render_cfg = get_effective_item_spectrogram_render_settings(
        item,
        cfg,
        custom_freq_min_hz=y_axis_min_hz,
        custom_freq_max_hz=y_axis_max_hz,
    )
    display_y_min_hz, display_y_max_hz = resolve_item_display_frequency_limits(
        item,
        cfg,
        custom_freq_min_hz=y_axis_min_hz,
        custom_freq_max_hz=y_axis_max_hz,
    )
    request_render_cfg = dict(render_cfg)
    if request_render_cfg.get("source") == SPECTROGRAM_SOURCE_EXISTING:
        request_render_cfg.pop("win_dur_s", None)
        request_render_cfg.pop("overlap", None)
    payload = {
        "audio_path": item.get("audio_path"),
        "mat_path": item.get("mat_path"),
        "spectrogram_path": item.get("spectrogram_path"),
        "colormap": str(colormap or "default"),
        "y_axis_scale": str(y_axis_scale or "linear"),
        "y_axis_min_hz": display_y_min_hz,
        "y_axis_max_hz": display_y_max_hz,
        "color_min": color_min,
        "color_max": color_max,
        "render_cfg": request_render_cfg,
    }
    token = _urlsafe_b64encode_json(payload)
    # Include a compact query string so browser caches separate render settings independently.
    cache_key = urlencode(
        {
            "src": request_render_cfg.get("source"),
            "ov": request_render_cfg.get("overlap"),
            "wd": request_render_cfg.get("win_dur_s"),
            "fmin": request_render_cfg.get("freq_min_hz"),
            "fmax": request_render_cfg.get("freq_max_hz"),
            "rec": int(bool(render_cfg.get("item_override_applied"))),
            "custom": int(bool(render_cfg.get("custom_frequency_override_applied"))),
            "cm": colormap,
            "ys": y_axis_scale,
            "ymin": display_y_min_hz,
            "ymax": display_y_max_hz,
            "cmin": color_min,
            "cmax": color_max,
            # The same after a restart, so browsers keep the pictures they have.
            "rv": render_settings_version(),
        }
    )
    return f"{ITEM_IMAGE_PATH}{token}?{cache_key}"


def use_full_resolution_modal_image(cfg: Optional[dict], y_axis_scale: str) -> bool:
    display_cfg = (cfg or {}).get("display", {})
    if not isinstance(display_cfg, dict):
        display_cfg = {}
    mode = str(display_cfg.get("modal_render_mode", "full_resolution_image")).strip().lower()
    return mode in {"full_resolution_image", "lossless_image"} and y_axis_scale != "log"


def resolve_modal_image_target(viewport: Optional[dict]) -> tuple[Optional[int], Optional[int]]:
    if not isinstance(viewport, dict):
        return None, None

    def _bounded(value, minimum, maximum):
        try:
            parsed = int(round(float(value)))
        except (TypeError, ValueError):
            return None
        return max(minimum, min(maximum, parsed))

    return (
        _bounded(viewport.get("pixel_width"), MODAL_IMAGE_MIN_WIDTH, MODAL_IMAGE_MAX_WIDTH),
        _bounded(viewport.get("pixel_height"), MODAL_IMAGE_MIN_HEIGHT, MODAL_IMAGE_MAX_HEIGHT),
    )


def build_modal_image_request_src(
    item: dict,
    *,
    cfg: Optional[dict] = None,
    colormap: str = "default",
    y_axis_scale: str = "linear",
    y_axis_min_hz: Optional[float] = None,
    y_axis_max_hz: Optional[float] = None,
    color_min: Optional[float] = None,
    color_max: Optional[float] = None,
    max_width: Optional[int] = None,
    max_height: Optional[int] = None,
) -> str:
    card_src = build_item_image_request_src(
        item,
        cfg=cfg,
        colormap=colormap,
        y_axis_scale=y_axis_scale,
        y_axis_min_hz=y_axis_min_hz,
        y_axis_max_hz=y_axis_max_hz,
        color_min=color_min,
        color_max=color_max,
    )
    modal_src = card_src.replace(ITEM_IMAGE_PATH, MODAL_IMAGE_PATH, 1)
    target_width = resolve_modal_image_target({"pixel_width": max_width})[0]
    target_height = resolve_modal_image_target({"pixel_height": max_height})[1]
    if target_width is not None:
        modal_src = f"{modal_src}&mw={target_width}"
    if target_height is not None:
        modal_src = f"{modal_src}&mh={target_height}"
    return modal_src


ITEM_IMAGE_PATH = "/item-image/"
MODAL_IMAGE_PATH = "/modal-image/"
MODAL_SOURCES_PATH = "/modal-image-sources/"


def item_image_request(payload: dict) -> Tuple[dict, dict, dict]:
    """The clip, config and display settings an image URL's token stands for."""
    item = {
        "audio_path": payload.get("audio_path"),
        "mat_path": payload.get("mat_path"),
        "spectrogram_path": payload.get("spectrogram_path"),
    }
    cfg = {"spectrogram_render": payload.get("render_cfg") or {}}
    display = {
        "colormap": str(payload.get("colormap") or "default"),
        "y_axis_scale": str(payload.get("y_axis_scale") or "linear"),
        "y_axis_min_hz": payload.get("y_axis_min_hz"),
        "y_axis_max_hz": payload.get("y_axis_max_hz"),
        "color_min": payload.get("color_min"),
        "color_max": payload.get("color_max"),
    }
    return item, cfg, display


def _query_number(query: dict, name: str, kind, default=None):
    try:
        return kind(query[name][-1])
    except (KeyError, IndexError, TypeError, ValueError):
        return default


class ModalImageRequest:
    """A ``/modal-image/`` URL, read the same way whether a browser asks for it
    or the server draws it ahead of time, so both share one cached picture."""

    def __init__(self, token: str, query_string: str):
        self.payload = decode_item_image_request(token)
        query = parse_qs(query_string or "", keep_blank_values=True)
        if self.payload is None:
            return
        self.item, self.cfg, self.display = item_image_request(self.payload)
        self.display["color_min"] = _query_number(query, "tile_zmin", float, self.display["color_min"])
        self.display["color_max"] = _query_number(query, "tile_zmax", float, self.display["color_max"])
        self.tile = {
            "tile_row_start": _query_number(query, "tile_r0", int),
            "tile_row_end": _query_number(query, "tile_r1", int),
            "tile_column_start": _query_number(query, "tile_c0", int),
            "tile_column_end": _query_number(query, "tile_c1", int),
            "max_width": _query_number(query, "mw", int),
            "max_height": _query_number(query, "mh", int),
        }

    @classmethod
    def from_url(cls, url: str) -> "ModalImageRequest":
        path, _, query = str(url or "").partition("?")
        return cls(path.rpartition("/")[2], query)

    def version(self) -> Optional[str]:
        return item_image_version(self.item, self.cfg, tile=tuple(self.tile.values()), **self.display)

    def render(self) -> Optional[bytes]:
        return render_item_modal_image(self.item, self.cfg, **self.display, **self.tile)


def modal_image_sources_url(image_src: Optional[str], cfg: Optional[dict]) -> Optional[str]:
    """Where the browser can ask which images a clip's modal view will show
    (a long clip is several); ``image_src`` is build_modal_image_request_src's."""
    if not image_src or not image_src.startswith(MODAL_IMAGE_PATH):
        return None
    options = {"tile_s": modal_tile_seconds(cfg) or 0, "tm": get_modal_transport_mode(cfg)}
    return f"{image_src.replace(MODAL_IMAGE_PATH, MODAL_SOURCES_PATH, 1)}&{urlencode(options)}"


def card_modal_sources_url(item: dict, *, cfg: Optional[dict], y_axis_scale: str, **display) -> Optional[str]:
    """The ``modal_image_sources_url`` of the view a card opens. The browser
    knows how large that is and fills in ``mw`` and ``mh`` (modal_preload.js)."""
    if not (item.get("mat_path") or item.get("audio_path")):
        return None
    if not use_full_resolution_modal_image(cfg, y_axis_scale):
        return None
    image_src = build_modal_image_request_src(
        item, cfg=cfg, y_axis_scale=y_axis_scale, max_width=1, max_height=1, **display
    )
    return modal_image_sources_url(image_src, cfg)


def resolve_modal_image_sources(sources_url: str) -> List[str]:
    """The images behind a ``modal_image_sources_url``: exactly the ones the
    clip's figure asks for when it opens."""
    image_src, _, options = str(sources_url or "").rpartition("&tile_s=")
    if not image_src.startswith(MODAL_SOURCES_PATH):
        return []
    image_src = image_src.replace(MODAL_SOURCES_PATH, MODAL_IMAGE_PATH, 1)
    requested = ModalImageRequest.from_url(image_src)
    if requested.payload is None:
        return []
    query = parse_qs(f"tile_s={options}")
    return modal_image_sources(
        requested.item,
        requested.cfg,
        image_src,
        tile_seconds=_query_number(query, "tile_s", float) or None,
        transport_mode=_query_number(query, "tm", str, "float32"),
        max_width=requested.tile["max_width"],
        max_height=requested.tile["max_height"],
        **{name: requested.display[name] for name in (
            "y_axis_min_hz", "y_axis_max_hz", "color_min", "color_max",
        )},
    )


def _draw_images(url: str) -> None:
    if url.startswith(ITEM_IMAGE_PATH):
        payload = decode_item_image_request(url.partition("?")[0].rpartition("/")[2])
        if payload is not None:
            item, cfg, display = item_image_request(payload)
            render_item_image(item, cfg, **display)
        return
    sources = resolve_modal_image_sources(url) if url.startswith(MODAL_SOURCES_PATH) else [url]
    for source in sources:
        requested = ModalImageRequest.from_url(source)
        if requested.payload is not None:
            requested.render()


def prepare_images_in_background(
    urls: Iterable[Any], *, priority: int = PRIORITY_NEARBY_CLIP, batch: Optional[int] = None
) -> int:
    """Draw these card or modal images (or all of a clip's, for a
    ``modal_image_sources_url``), in this order, while nobody is waiting."""
    batch = background_renderer.new_batch() if batch is None else batch
    return sum(
        background_renderer.submit(
            ("images", url), lambda url=url: _draw_images(url),
            priority=priority, batch=batch,
        )
        for url in dict.fromkeys(url for url in urls if isinstance(url, str))
        if url.startswith((ITEM_IMAGE_PATH, MODAL_SOURCES_PATH, MODAL_IMAGE_PATH))
    )


def image_file_to_base64(image_path: str) -> str:
    if not image_path or not os.path.exists(image_path):
        return ""
    if image_path in _file_image_cache:
        return _file_image_cache[image_path]

    with open(image_path, "rb") as f:
        encoded = base64.b64encode(f.read()).decode("utf-8")

    suffix = os.path.splitext(image_path)[1].lower()
    mime_type = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }.get(suffix, "image/png")

    data_uri = f"data:{mime_type};base64,{encoded}"
    _file_image_cache[image_path] = data_uri
    return data_uri


def get_item_image_src(
    item: dict,
    colormap: str = "default",
    y_axis_scale: str = "linear",
    y_axis_min_hz: Optional[float] = None,
    y_axis_max_hz: Optional[float] = None,
    color_min: Optional[float] = None,
    color_max: Optional[float] = None,
    cfg: Optional[dict] = None,
) -> Optional[str]:
    if not item:
        return None

    render_cfg = get_effective_item_spectrogram_render_settings(
        item,
        cfg,
        custom_freq_min_hz=y_axis_min_hz,
        custom_freq_max_hz=y_axis_max_hz,
    )
    source = render_cfg.get("source")
    use_existing = source == SPECTROGRAM_SOURCE_EXISTING

    if source == SPECTROGRAM_SOURCE_AUDIO_GENERATED:
        return build_item_image_request_src(
            item,
            cfg=cfg,
            colormap=colormap,
            y_axis_scale=y_axis_scale,
            y_axis_min_hz=y_axis_min_hz,
            y_axis_max_hz=y_axis_max_hz,
            color_min=color_min,
            color_max=color_max,
        )

    requires_dynamic_render = any(
        value is not None and value != ""
        for value in (y_axis_min_hz, y_axis_max_hz, color_min, color_max)
    ) or colormap != "default" or y_axis_scale != "linear"

    if item.get("image_src") and not requires_dynamic_render:
        return item["image_src"]

    if use_existing and not requires_dynamic_render:
        spectrogram_path = item.get("spectrogram_path")
        if spectrogram_path and os.path.splitext(spectrogram_path)[1].lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            return image_file_to_base64(spectrogram_path)

    mat_path = item.get("mat_path")
    audio_path = item.get("audio_path")
    if mat_path or audio_path:
        return build_item_image_request_src(
            item,
            cfg=cfg,
            colormap=colormap,
            y_axis_scale=y_axis_scale,
            y_axis_min_hz=y_axis_min_hz,
            y_axis_max_hz=y_axis_max_hz,
            color_min=color_min,
            color_max=color_max,
        )

    dynamic_src = generate_item_image_cached(
        item,
        cfg,
        colormap=colormap,
        y_axis_scale=y_axis_scale,
        y_axis_min_hz=y_axis_min_hz,
        y_axis_max_hz=y_axis_max_hz,
        color_min=color_min,
        color_max=color_max,
    )
    if dynamic_src:
        return dynamic_src

    return None
