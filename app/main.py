import os
from typing import Dict

import dash
import dash_bootstrap_components as dbc
import numpy as np
from flask import Response, abort, jsonify, redirect, request, send_file, url_for

from app.layouts.main_layout import create_main_layout
from app.callbacks import register_callbacks
from app.services.evidence_figures import evidence_figure_path
from app.defaults import (
    DEFAULT_AUDIO_CACHE_MAX_AGE,
    DEFAULT_AUDIO_LEGACY_FILENAME_ROUTE,
    DEFAULT_AUDIO_MP3_BITRATE,
    DEFAULT_AUDIO_STALE_IF_ERROR,
    DEFAULT_AUDIO_STALE_WHILE_REVALIDATE,
    DEFAULT_AUDIO_TRANSPORT,
)
from app.utils.audio_request import decode_audio_request, encode_audio_request
from app.utils.audio_transport import (
    DEFAULT_AUDIO_CACHE_DIR,
    build_audio_transport_query,
    normalize_audio_transport,
    resolve_audio_delivery_path,
)
from app.utils.background_render import PRIORITY_THIS_PAGE
from app.utils.http_performance import install_http_performance
from app.utils.image_processing import (
    fit_modal_matrix_to_pixel_bounds,
    item_image_version,
    render_item_image,
    resolve_item_modal_matrix,
)
from app.utils.image_utils import (
    MODAL_SOURCES_PATH,
    ModalImageRequest,
    decode_item_image_request,
    item_image_request,
    prepare_images_in_background,
    resolve_modal_image_sources,
)

# A picture's URL names its clip and display settings, so a browser may show its
# copy at once; it checks behind the scenes (ETag) that the file is unchanged.
IMAGE_CACHE_CONTROL = "private, max-age=300, stale-while-revalidate=604800"
# Clips a page may ask to have drawn ahead in one go.
MAX_PREPARED_CLIPS = 48


# Global audio search roots (updated on data load)
_audio_search_roots = []
_normalized_audio_search_roots = []


def set_audio_roots(roots):
    global _audio_search_roots, _normalized_audio_search_roots
    _audio_search_roots = [r for r in roots if r]
    _normalized_audio_search_roots = [
        os.path.abspath(r)
        for r in _audio_search_roots
        if r and os.path.exists(r)
    ]


def _is_audio_path_allowed(audio_path, fallback_root=None):
    if not audio_path:
        return False
    candidate = os.path.abspath(audio_path)
    allowed_roots = list(_normalized_audio_search_roots)
    if fallback_root and os.path.exists(fallback_root):
        allowed_roots.append(os.path.abspath(fallback_root))

    for root in allowed_roots:
        try:
            if os.path.commonpath([candidate, root]) == root:
                return True
        except ValueError:
            continue
    return False


def _configured_audio_roots(config):
    data_cfg = config.get("data", {}) if isinstance(config.get("data"), dict) else {}
    label_cfg = config.get("label", {}) if isinstance(config.get("label"), dict) else {}
    verify_cfg = config.get("verify", {}) if isinstance(config.get("verify"), dict) else {}
    nested_verify_cfg = (
        data_cfg.get("verify", {}) if isinstance(data_cfg.get("verify"), dict) else {}
    )
    candidates = [
        label_cfg.get("audio_folder"),
        verify_cfg.get("dashboard_root"),
        data_cfg.get("audio_folder"),
        data_cfg.get("data_dir"),
        nested_verify_cfg.get("dashboard_root"),
    ]
    roots = []
    for candidate in candidates:
        if not candidate or not os.path.exists(candidate):
            continue
        normalized = os.path.abspath(candidate)
        if normalized not in roots:
            roots.append(normalized)
    return roots


def _coerce_non_negative_int(value, default):
    try:
        if value is None or value == "":
            return int(default)
        return max(0, int(value))
    except (TypeError, ValueError):
        return int(default)


def _coerce_bool(value, default):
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


def _get_audio_config(config):
    audio_cfg = config.get("audio", {})
    return audio_cfg if isinstance(audio_cfg, dict) else {}


def _build_cache_control_header(max_age, stale_while_revalidate=None, stale_if_error=None):
    parts = [
        "private",
        "no-transform",
        f"max-age={max(0, int(max_age))}",
    ]
    if stale_while_revalidate is not None:
        parts.append(f"stale-while-revalidate={max(0, int(stale_while_revalidate))}")
    if stale_if_error is not None:
        parts.append(f"stale-if-error={max(0, int(stale_if_error))}")
    return ", ".join(parts)


def _build_audio_response(audio_path, *, cache_max_age, stale_while_revalidate, stale_if_error):
    response = send_file(
        audio_path,
        as_attachment=False,
        conditional=True,
        max_age=cache_max_age,
        etag=True,
    )
    # A browser that already holds part of a recording asks for that part with the
    # version it has. Werkzeug sends the bytes again whenever a range is named;
    # HTTP has the version decide first (RFC 9110, 13.2.2), so say "unchanged".
    if response.status_code == 206 and request.if_none_match.contains_weak(response.get_etag()[0] or ""):
        unchanged = Response(status=304)
        for name in ("ETag", "Last-Modified", "Date"):
            if name in response.headers:
                unchanged.headers[name] = response.headers[name]
        response.close()
        response = unchanged
    response.headers["Cache-Control"] = _build_cache_control_header(
        cache_max_age,
        stale_while_revalidate=stale_while_revalidate,
        stale_if_error=stale_if_error,
    )
    response.headers["Accept-Ranges"] = "bytes"
    return response


def _find_audio_path_by_filename(filename, fallback_root=None):
    search_roots = list(_audio_search_roots)
    if not search_roots:
        search_roots = [fallback_root]

    for root in [r for r in search_roots if r and os.path.exists(r)]:
        candidate = os.path.join(root, filename)
        if os.path.exists(candidate):
            return candidate

        for dirpath, _, files in os.walk(root):
            if filename in files:
                return os.path.join(dirpath, filename)

    return None


def create_app(config: Dict) -> dash.Dash:
    # Get the absolute path to assets folder relative to package
    this_dir = os.path.dirname(os.path.abspath(__file__))
    assets_path = os.path.join(this_dir, 'assets')
    
    app = dash.Dash(
        __name__,
        title="Hydrophone Acoustic Review Suite",
        update_title=None,
        assets_folder=assets_path,
        external_stylesheets=[
            dbc.themes.BOOTSTRAP,
            "https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css",
            "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.10.0/font/bootstrap-icons.css",
        ],
        suppress_callback_exceptions=True,
    )

    app.layout = create_main_layout(config)
    register_callbacks(app, config)
    configured_audio_roots = _configured_audio_roots(config)
    audio_cfg = _get_audio_config(config)
    audio_transport = normalize_audio_transport(
        audio_cfg.get("transport", DEFAULT_AUDIO_TRANSPORT)
    )
    audio_mp3_bitrate = str(audio_cfg.get("mp3_bitrate", DEFAULT_AUDIO_MP3_BITRATE))
    audio_flac_sample_rate = audio_cfg.get("flac_sample_rate")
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

    # Serve audio files by filename lookup in configured roots
    @app.server.route("/audio/<filename>")
    def serve_audio(filename):
        if not audio_legacy_filename_route:
            abort(404)

        fallback_root = config.get("label", {}).get("audio_folder")
        audio_path = _find_audio_path_by_filename(filename, fallback_root=fallback_root)
        if not audio_path:
            abort(404)

        token = encode_audio_request(audio_path)
        if not token:
            abort(404)

        query = build_audio_transport_query(
            transport=request.args.get("transport") or audio_transport,
            mp3_bitrate=request.args.get("mp3_bitrate") or audio_mp3_bitrate,
            flac_sample_rate=request.args.get("sample_rate") or audio_flac_sample_rate,
        )
        return redirect(url_for("serve_audio_file", token=token) + query, code=308)

    @app.server.route("/audio-file/<token>")
    def serve_audio_file(token):
        payload = decode_audio_request(token)
        if not payload:
            abort(404)

        audio_path = payload.get("audio_path")
        fallback_root = config.get("label", {}).get("audio_folder")
        if not audio_path or not os.path.exists(audio_path):
            abort(404)
        if not (
            _is_audio_path_allowed(audio_path, fallback_root=fallback_root)
            or any(_is_audio_path_allowed(audio_path, fallback_root=root) for root in configured_audio_roots)
        ):
            abort(404)

        requested_transport = normalize_audio_transport(
            request.args.get("transport") or audio_cfg.get("transport", DEFAULT_AUDIO_TRANSPORT)
        )
        requested_bitrate = request.args.get("mp3_bitrate") or audio_cfg.get("mp3_bitrate", DEFAULT_AUDIO_MP3_BITRATE)
        cache_dir = audio_cfg.get("cache_dir", DEFAULT_AUDIO_CACHE_DIR)
        delivery_path = resolve_audio_delivery_path(
            audio_path,
            transport=requested_transport,
            mp3_bitrate=requested_bitrate,
            flac_sample_rate=request.args.get("sample_rate") or audio_flac_sample_rate,
            cache_dir=cache_dir,
        )
        if not delivery_path or not os.path.exists(delivery_path):
            abort(404)

        return _build_audio_response(
            delivery_path,
            cache_max_age=audio_cache_max_age,
            stale_while_revalidate=audio_stale_while_revalidate,
            stale_if_error=audio_stale_if_error,
        )

    def serve_picture(version, render):
        response = Response(mimetype="image/png")
        response.headers["Cache-Control"] = IMAGE_CACHE_CONTROL
        if version:
            response.set_etag(version)
            if request.if_none_match.contains_weak(version):
                response.status_code = 304
                return response
        image_bytes = render()
        if not image_bytes:
            abort(404)
        response.set_data(image_bytes)
        return response

    @app.server.route("/item-image/<token>")
    def serve_item_image(token):
        payload = decode_item_image_request(token)
        if not payload:
            abort(400)
        item, cfg, display = item_image_request(payload)
        return serve_picture(
            item_image_version(item, cfg, **display),
            lambda: render_item_image(item, cfg, **display),
        )

    @app.server.route("/evidence-figure/<item_id>")
    def serve_evidence_figure(item_id):
        # A clip's evidence figure (config evidence_figures); read-only.
        path = evidence_figure_path(config.get("evidence_figures"), item_id)
        if path is None:
            abort(404)
        response = send_file(path, mimetype="image/png", conditional=True)
        response.headers["Cache-Control"] = "private, max-age=300"
        return response

    @app.server.route("/modal-image/<token>")
    def serve_modal_image(token):
        requested = ModalImageRequest(token, request.query_string.decode("utf-8", "replace"))
        if not requested.payload:
            abort(400)
        return serve_picture(requested.version(), requested.render)

    @app.server.route(f"{MODAL_SOURCES_PATH}<token>")
    def serve_modal_image_sources(token):
        # Which images a clip's modal view will show, so they can be fetched early.
        query = request.query_string.decode("utf-8", "replace")
        response = jsonify(images=resolve_modal_image_sources(f"{MODAL_SOURCES_PATH}{token}?{query}"))
        response.headers["Cache-Control"] = IMAGE_CACHE_CONTROL
        return response

    @app.server.route("/modal-image-prepare", methods=["POST"])
    def prepare_modal_images():
        # The clips on the page, to be drawn while nobody is waiting.
        body = request.get_json(silent=True)
        urls = body.get("urls") if isinstance(body, dict) else None
        if not isinstance(urls, list):
            abort(400)
        prepare_images_in_background(urls[:MAX_PREPARED_CLIPS], priority=PRIORITY_THIS_PAGE)
        return Response(status=204)

    @app.server.route("/modal-data/<token>")
    def serve_modal_data(token):
        payload = decode_item_image_request(token)
        if not payload:
            abort(400)
        item, cfg, display = item_image_request(payload)
        matrix = resolve_item_modal_matrix(
            item,
            cfg,
            y_axis_min_hz=display["y_axis_min_hz"],
            y_axis_max_hz=display["y_axis_max_hz"],
        )
        if matrix is None or matrix.ndim != 2:
            abort(404)
        row_start = request.args.get("tile_r0", default=0, type=int)
        row_end = request.args.get("tile_r1", default=matrix.shape[0], type=int)
        column_start = request.args.get("tile_c0", default=0, type=int)
        column_end = request.args.get("tile_c1", default=matrix.shape[1], type=int)
        row_start = max(0, min(matrix.shape[0], row_start))
        row_end = max(row_start, min(matrix.shape[0], row_end))
        column_start = max(0, min(matrix.shape[1], column_start))
        column_end = max(column_start, min(matrix.shape[1], column_end))
        if row_end <= row_start or column_end <= column_start:
            abort(400)
        matrix = matrix[row_start:row_end, column_start:column_end]
        matrix = fit_modal_matrix_to_pixel_bounds(
            matrix,
            max_width=request.args.get("mw", type=int),
            max_height=request.args.get("mh", type=int),
        )
        matrix = matrix.astype("<f4", copy=False)
        rows, columns = matrix.shape
        dtype = "float32-le"
        data = matrix.tobytes(order="C")
        if request.args.get("enc") == "shuffle":
            # Each value's first bytes together, then the second ones and so on:
            # the same numbers, which then compress by about a third.
            dtype = "float32-le-shuffled"
            data = np.frombuffer(data, dtype=np.uint8).reshape(-1, 4).T.tobytes()
        return Response(
            data,
            mimetype="application/octet-stream",
            headers={
                "Cache-Control": IMAGE_CACHE_CONTROL,
                "X-Spectrogram-Rows": str(rows),
                "X-Spectrogram-Columns": str(columns),
                "X-Spectrogram-Dtype": dtype,
            },
        )

    install_http_performance(app.server)
    return app
