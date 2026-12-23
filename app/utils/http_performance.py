"""Fewer bytes and round trips for reviewers on a slow link.

The app is served by Flask's own server, straight to browsers over a VPN, so
what a web proxy would normally do (compress text, let browsers keep files that
name their version) happens here. Pictures and audio are sent as they are.
"""

import gzip
import re
import threading
from collections import OrderedDict
from typing import Optional

from flask import Flask, Response, request
from werkzeug.serving import WSGIRequestHandler

COMPRESSED_TYPES = {
    "application/javascript",
    "application/json",
    "application/octet-stream",
    "image/svg+xml",
    "text/css",
    "text/html",
    "text/javascript",
    "text/plain",
}
MIN_COMPRESSED_BYTES = 1024
# Scripts and styles are compressed once and kept; answers to callbacks are
# different every time, so they get a quick pass.
STATIC_LEVEL = 9
DYNAMIC_LEVEL = 5
STATIC_CACHE_BYTES = 64 * 1024 * 1024
STATIC_PATHS = ("/assets/", "/_dash-component-suites/", "/_favicon.ico")
IMMUTABLE = "public, max-age=31536000, immutable"
_VERSION_RE = re.compile(r"^\d+(\.\d+)?$")


class QuickRequestHandler(WSGIRequestHandler):
    """Sends the end of each response at once. By default the system holds a
    last small packet back until the browser confirms the one before, which
    adds a round trip to every request."""

    disable_nagle_algorithm = True


class _CompressedFiles:
    def __init__(self, max_bytes: int):
        self._max_bytes = max_bytes
        self._entries: "OrderedDict[tuple, bytes]" = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    def get(self, key: tuple, data: bytes) -> bytes:
        with self._lock:
            found = self._entries.get(key)
            if found is not None:
                self._entries.move_to_end(key)
                return found
        packed = gzip.compress(data, STATIC_LEVEL, mtime=0)
        with self._lock:
            if key not in self._entries:
                self._entries[key] = packed
                self._bytes += len(packed)
            while self._bytes > self._max_bytes and len(self._entries) > 1:
                self._bytes -= len(self._entries.popitem(last=False)[1])
        return packed


def _is_static(path: str) -> bool:
    return any(part in path for part in STATIC_PATHS)


def _static_key(response: Response) -> tuple:
    return (request.path, response.headers.get("ETag"), response.headers.get("Last-Modified"), response.content_length)


def _should_compress(response: Response) -> bool:
    return (
        request.method != "HEAD"
        and response.status_code == 200
        and response.mimetype in COMPRESSED_TYPES
        and "Content-Encoding" not in response.headers
        and "Content-Range" not in response.headers
        and "no-transform" not in response.headers.get("Cache-Control", "")
        and not (response.is_streamed and not response.direct_passthrough)
    )


def _compress(response: Response, files: _CompressedFiles) -> None:
    static = _is_static(request.path)
    key = _static_key(response) if static else None
    response.direct_passthrough = False
    data = response.get_data()
    if len(data) < MIN_COMPRESSED_BYTES:
        return
    packed = files.get((*key, len(data)), data) if static else gzip.compress(data, DYNAMIC_LEVEL, mtime=0)
    if len(packed) >= len(data):
        return
    response.set_data(packed)
    response.headers["Content-Encoding"] = "gzip"
    etag, _weak = response.get_etag()
    if etag:
        response.set_etag(etag, weak=True)


def _accepts_gzip() -> bool:
    return request.accept_encodings["gzip"] > 0


def install_http_performance(server: Flask) -> None:
    files = _CompressedFiles(STATIC_CACHE_BYTES)

    @server.after_request
    def finish_response(response: Response) -> Response:
        # Dash adds an asset's time of change to its address (?m=), so a browser
        # that has that version need not ask again on every page load.
        version: Optional[str] = request.args.get("m")
        if (
            "/assets/" in request.path
            and version
            and _VERSION_RE.match(version)
            and response.status_code in (200, 304)
        ):
            response.headers["Cache-Control"] = IMMUTABLE
        if response.mimetype in COMPRESSED_TYPES:
            response.vary.add("Accept-Encoding")
            if _accepts_gzip() and _should_compress(response):
                _compress(response, files)
        return response
