"""Smaller PNGs with exactly the pixels Matplotlib would draw.

A spectrogram has at most as many colours as its colormap, so a palette PNG
(one byte per pixel) holds the same picture as Matplotlib's RGBA one (four) in
about a third of the bytes, and encodes many times faster.
"""

import zlib
from functools import lru_cache
from io import BytesIO
from typing import Optional, Tuple

import matplotlib
import matplotlib.colors as mcolors
import numpy as np
from matplotlib.image import imsave
from PIL import Image

from app.utils.colmap_hyd import colmap_hyd_py

# zlib's default; higher levels are slower and gain under 1% on spectrograms.
PNG_COMPRESS_LEVEL = 6


def _save_palette_png(image: Image.Image, **options) -> bytes:
    """The smallest of zlib's ways to pack the same pixels.

    A noisy spectrogram hardly ever repeats itself, so looking for repeats
    (zlib's default) makes it about 10% larger and takes ten times as long as
    coding each pixel alone. Pictures with flat areas do gain from it."""
    def packed(strategy):
        buffer = BytesIO()
        image.save(
            buffer, format="PNG", compress_level=PNG_COMPRESS_LEVEL, compress_type=strategy, **options
        )
        return buffer.getvalue()

    alone, runs = packed(zlib.Z_HUFFMAN_ONLY), packed(zlib.Z_RLE)
    if len(runs) > 0.97 * len(alone):
        return min(alone, runs, key=len)
    return min(runs, packed(zlib.Z_DEFAULT_STRATEGY), key=len)


def spectrogram_colormap(name: str) -> mcolors.Colormap:
    if name == "hydrophone":
        return mcolors.ListedColormap(colmap_hyd_py(36, 3))
    return matplotlib.colormaps["viridis"]


@lru_cache(maxsize=8)
def _palette(name: str) -> Optional[bytes]:
    """The colormap's colours as RGB bytes, or None if a palette can't hold them."""
    colormap = spectrogram_colormap(name)
    if colormap.N > 256:
        return None
    colours = np.asarray(colormap(np.arange(colormap.N), bytes=True))
    if not np.all(colours[:, 3] == 255):
        return None
    return colours[:, :3].tobytes()


def _palette_indices(matrix: np.ndarray, vmin: float, vmax: float, colours: int) -> Optional[np.ndarray]:
    """Each cell's colour number, worked out as Colormap.__call__ does; None
    where a cell has no colour (NaN), which a palette PNG here can't show."""
    scaled = np.ma.getdata(mcolors.Normalize(vmin=vmin, vmax=vmax)(matrix))
    if not np.isfinite(scaled).all():
        return None
    scaled = np.multiply(scaled, colours)
    # Below the range takes the first colour, above it (or at its top) the last.
    return np.clip(scaled, 0, colours - 1).astype(np.uint8)


def encode_colormapped_png(matrix: np.ndarray, *, colormap: str, vmin: float, vmax: float) -> bytes:
    """A lossless PNG of ``matrix`` with row 0 at the bottom: the same pixels as
    ``matplotlib.image.imsave(..., origin="lower")``."""
    source = np.asarray(matrix)
    buffer = BytesIO()
    palette = _palette(colormap)
    indices = (
        _palette_indices(source, vmin, vmax, len(palette) // 3)
        if palette is not None and source.dtype.kind == "f"
        else None
    )
    if indices is None:
        imsave(
            buffer, source, format="png", cmap=spectrogram_colormap(colormap),
            vmin=vmin, vmax=vmax, origin="lower",
        )
        return buffer.getvalue()
    image = Image.fromarray(np.ascontiguousarray(indices[::-1]))
    image.putpalette(palette)
    return _save_palette_png(image)


def _as_palette(pixels: np.ndarray) -> Optional[Tuple[np.ndarray, np.ndarray]]:
    """An RGBA picture's colours and which one each pixel has, if 256 will do."""
    height, width = pixels.shape[:2]
    packed = np.ascontiguousarray(pixels).view(np.uint32).reshape(height, width)
    colours, indices = np.unique(packed, return_inverse=True)
    if colours.size > 256:
        return None
    return colours.view(np.uint8).reshape(-1, 4), indices.reshape(height, width).astype(np.uint8)


def shrink_png(png: bytes) -> bytes:
    """The same picture as a palette PNG when it has few enough colours and
    that is smaller; otherwise the PNG unchanged."""
    with Image.open(BytesIO(png)) as image:
        if image.mode != "RGBA":
            return png
        reduced = _as_palette(np.asarray(image))
    if reduced is None:
        return png
    colours, indices = reduced
    image = Image.fromarray(indices)
    image.putpalette(colours[:, :3].tobytes())
    options = {}
    if not np.all(colours[:, 3] == 255):
        options["transparency"] = colours[:, 3].tobytes()
    smaller = _save_palette_png(image, **options)
    return smaller if len(smaller) < len(png) else png
