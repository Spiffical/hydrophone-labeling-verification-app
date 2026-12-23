"""Faster loading must never change a picture, a level or a recording."""

import gzip
import io
import os
import threading
from urllib.parse import urlsplit

import numpy as np
import pytest
import soundfile as sf
import torch
from flask import Flask
from matplotlib.image import imsave
from PIL import Image
from scipy.io import savemat

import app.utils.image_processing as ip
from app.callbacks.common.register_helpers import build_grid, prepare_page_in_background
from app.components.spectrogram_card import create_spectrogram_card
from app.main import create_app, set_audio_roots
from app.utils.audio_request import encode_audio_request
from app.utils.background_render import BackgroundRenderer
from app.utils.http_performance import install_http_performance
from app.utils.image_utils import (
    build_item_image_request_src,
    build_modal_image_request_src,
    get_item_image_src,
    modal_image_sources_url,
    resolve_modal_image_sources,
)
from app.utils.png_encoding import encode_colormapped_png, shrink_png, spectrogram_colormap
from app.utils.render_disk_cache import RenderDiskCache


@pytest.fixture(autouse=True)
def _fresh_render_state():
    ip._clear_render_caches()
    yield
    ip.background_renderer.wait_idle(10)
    ip.set_render_cache_options(None)
    ip.set_auto_contrast(None)
    ip.set_display_processing(None)
    ip._clear_render_caches()


def _pixels(png):
    with Image.open(io.BytesIO(png)) as image:
        return np.asarray(image.convert("RGBA"))


def _write_mat(path, seconds=300.0, columns=600, rows=120, seed=1):
    rng = np.random.default_rng(seed)
    psd = 10 ** (rng.normal(4.0, 0.6, (rows, columns)) + np.linspace(1, 0, rows)[:, None])
    savemat(path, {"P": psd, "F": np.linspace(0, 1000, rows), "T": np.linspace(0, seconds, columns)})
    return str(path)


def _write_audio(path, seconds=6.0, rate=8000, seed=2):
    time = np.arange(int(seconds * rate)) / rate
    noise = np.random.default_rng(seed).normal(0, 0.05, time.size)
    sf.write(path, 0.3 * np.sin(2 * np.pi * (300 + 40 * time) * time) + noise, rate, subtype="PCM_24")
    return str(path)


GENERATED = {
    "spectrogram_render": {
        "source": "audio_generated", "win_dur_s": 0.1, "overlap": 0.9, "freq_min_hz": 50, "freq_max_hz": 2000,
    }
}


# --- the same pictures ----------------------------------------------------

@pytest.mark.parametrize("colormap", ["default", "hydrophone"])
@pytest.mark.parametrize("limits", [(-80.0, -20.0), (-55.0, -50.0), (-200.0, 100.0)])
@pytest.mark.parametrize("dtype", [np.float32, np.float64])
def test_palette_png_has_matplotlibs_pixels(colormap, limits, dtype):
    levels = np.random.default_rng(0).normal(-50, 15, (67, 131)).astype(dtype)
    # Values exactly on the limits are where rounding would show.
    levels[0, :2] = limits
    expected = io.BytesIO()
    imsave(
        expected, levels, format="png", cmap=spectrogram_colormap(colormap),
        vmin=limits[0], vmax=limits[1], origin="lower",
    )

    png = encode_colormapped_png(levels, colormap=colormap, vmin=limits[0], vmax=limits[1])

    assert np.array_equal(_pixels(png), _pixels(expected.getvalue()))
    assert len(png) < len(expected.getvalue())


def test_missing_levels_are_drawn_as_matplotlib_draws_them():
    levels = np.random.default_rng(0).normal(-50, 15, (20, 30))
    levels[3, 4] = np.nan
    expected = io.BytesIO()
    imsave(expected, levels, format="png", cmap=spectrogram_colormap("default"), vmin=-80, vmax=-20, origin="lower")

    png = encode_colormapped_png(levels, colormap="default", vmin=-80, vmax=-20)

    assert np.array_equal(_pixels(png), _pixels(expected.getvalue()))


@pytest.mark.parametrize("flat", [True, False])
def test_shrunk_png_keeps_every_pixel(flat):
    rng = np.random.default_rng(3)
    colours = rng.integers(0, 256, (40, 4), dtype=np.uint8)
    picked = np.zeros((64, 64), dtype=int) if flat else rng.integers(0, 40, (64, 64))
    source = io.BytesIO()
    Image.fromarray(colours[picked]).save(source, format="PNG")

    small = shrink_png(source.getvalue())

    assert np.array_equal(_pixels(small), colours[picked])
    assert len(small) <= len(source.getvalue())


def test_levels_worked_out_in_blocks_equal_the_whole_clip(monkeypatch):
    audio = np.random.default_rng(5).normal(0, 0.1, 50_000).astype(np.float32)
    win, hop = 512, 51
    spectrum = torch.stft(
        torch.from_numpy(audio), n_fft=win, hop_length=hop, win_length=win,
        window=torch.hann_window(win, periodic=True, dtype=torch.float32), center=False, return_complex=True,
    )
    power = torch.abs(spectrum).pow(2.0)
    whole = 10.0 * torch.log10(torch.clamp(power / float(power.max()), min=1e-10))

    monkeypatch.setattr(ip, "_STFT_BLOCK_CELLS", 40 * (win // 2 + 1))
    assert np.array_equal(ip._band_levels_db(audio, win, hop, 7, 130), whole[7:130].numpy())
    assert np.array_equal(
        ip._band_levels_db(np.zeros(5000, np.float32), win, hop, 0, 9), np.full((9, 1 + (5000 - win) // hop), -100.0, np.float32)
    )


@pytest.mark.parametrize("size", [1_000_001, 1_000_000, 400_000])
def test_quick_statistics_equal_numpys(size):
    rng = np.random.default_rng(size)
    for values in (rng.normal(0, 1, size), np.sort(rng.normal(0, 1, size)), np.round(rng.normal(0, 1, size)),
                   np.zeros(size)):
        values = values.astype(np.float32)
        assert ip._exact_median(values.copy()) == float(np.median(values))
    matrix = rng.normal(0, 1, (size // 1000, 1000)).astype(np.float32)
    assert np.array_equal(ip._row_percentiles(matrix, 25.0), np.percentile(matrix, 25.0, axis=1))


# --- the browser fetches early exactly what the clip will show ------------

@pytest.mark.parametrize(
    "seconds, columns, size", [(60.0, 300, (640, 512)), (300.0, 900, (640, 512)), (300.0, 900, (None, None))]
)
def test_early_images_are_the_ones_the_figure_shows(tmp_path, seconds, columns, size):
    item = {"mat_path": _write_mat(tmp_path / "a.mat", seconds, columns)}
    source = build_modal_image_request_src(item, cfg={}, max_width=size[0], max_height=size[1])
    figure, _ = ip.create_item_spectrogram_figure(
        item, {}, "default", image_source=source, image_target_width=size[0], image_target_height=size[1]
    )

    assert resolve_modal_image_sources(modal_image_sources_url(source, {})) == [
        image.source for image in figure.layout.images
    ]


def test_early_images_match_for_generated_clips_and_fixed_contrast(tmp_path):
    item = {"audio_path": _write_audio(tmp_path / "a.wav")}
    source = build_modal_image_request_src(
        item, cfg=GENERATED, colormap="hydrophone", color_min=-60, color_max=-10, max_width=640, max_height=512
    )
    figure, _ = ip.create_item_spectrogram_figure(
        item, GENERATED, "hydrophone", color_min=-60, color_max=-10,
        image_source=source, image_target_width=640, image_target_height=512,
    )

    assert resolve_modal_image_sources(modal_image_sources_url(source, GENERATED)) == [
        image.source for image in figure.layout.images
    ]


def _grid_options(cfg):
    return {
        "colormap": "default", "y_axis_scale": "linear", "y_axis_min_hz": None, "y_axis_max_hz": None,
        "color_min": None, "color_max": None, "cfg": cfg,
    }


def _images(component):
    found = []

    def visit(node):
        if getattr(node, "_type", "") == "Img":
            found.append(node.to_plotly_json()["props"])
        children = getattr(node, "children", None)
        for child in children if isinstance(children, (list, tuple)) else [children]:
            if child is not None and not isinstance(child, str):
                visit(child)

    visit(component)
    return found


@pytest.mark.parametrize("cfg", [{}, GENERATED])
def test_cards_name_their_modal_images_and_are_drawn_ahead(tmp_path, cfg):
    item = {
        "item_id": "a", "mat_path": _write_mat(tmp_path / "a.mat"), "audio_path": _write_audio(tmp_path / "a.wav"),
    }
    options = _grid_options(cfg)
    grid = build_grid(
        [item], "label", items_per_page=1, get_item_image_src=get_item_image_src,
        create_spectrogram_card=create_spectrogram_card, **options,
    )
    pictures = [props for props in _images(grid) if props.get("data-lazy-spectrogram")]
    expected = modal_image_sources_url(
        build_modal_image_request_src(
            item, cfg=cfg, max_width=1, max_height=1,
            y_axis_min_hz=50 if cfg else None, y_axis_max_hz=2000 if cfg else None,
        ),
        cfg,
    )
    assert pictures[0]["data-modal-sources"].split("?")[1].endswith(expected.split("?")[1][-60:])
    assert "&mw=1&mh=1&" in pictures[0]["data-modal-sources"]

    del options["cfg"]
    prepare_page_in_background([item], cfg, get_item_image_src=get_item_image_src, **options)
    assert ip.background_renderer.wait_idle(20)
    drawn = len(ip.image_cache)
    assert drawn == len(pictures)

    client = create_app({"display": {}, "label": {}, "verify": {}}).server.test_client()
    for props in pictures:
        assert client.get(props["data-src"]).status_code == 200
    # Nothing new had to be drawn for the cards' own requests.
    assert len(ip.image_cache) == drawn


# --- caches ---------------------------------------------------------------

def test_memory_cache_is_limited_by_bytes_but_keeps_a_few():
    cache = ip._BoundedCache(100, max_bytes=10_000)
    for index in range(20):
        cache[index] = b"x" * 1000
    assert cache.bytes <= 10_000 and 19 in cache and 0 not in cache
    for index in range(4):
        cache[f"big{index}"] = b"x" * 9000
    assert len(cache) == ip._CACHE_MIN_ENTRIES
    cache.clear()
    assert cache.bytes == 0


def test_disk_cache_keeps_the_most_recently_used(tmp_path):
    cache = RenderDiskCache(str(tmp_path / "renders"), max_bytes=10_000)
    digests = [f"{index:02x}" + "0" * 62 for index in range(12)]
    cache._prune_due = False
    for digest in digests:
        cache.put(digest, b"y" * 1000)
    stranger = tmp_path / "renders" / "00" / "notes.txt"
    stranger.write_text("not ours")
    for age, digest in enumerate(reversed(digests)):
        path = cache._path(digest)
        if path.exists():
            os.utime(path, (1_700_000_000 - age, 1_700_000_000 - age))
    assert cache.get(digests[0]) == b"y" * 1000  # used now, so the last to go

    assert cache.prune() <= 9_000
    assert cache.get(digests[0]) is not None and cache.get(digests[-1]) is not None
    assert cache.get(digests[1]) is None
    assert stranger.exists()
    assert not RenderDiskCache(None, 10).enabled and not RenderDiskCache(str(tmp_path), 0).enabled


def test_pictures_survive_a_restart_and_follow_file_and_settings(tmp_path, monkeypatch):
    item = {"mat_path": _write_mat(tmp_path / "a.mat")}
    ip.set_render_cache_options({"render_cache_dir": str(tmp_path / "renders"), "render_cache_mb": 64})
    first = ip.render_item_modal_image(item, {}, max_width=400, max_height=300)

    ip._clear_render_caches()  # as after a restart
    with monkeypatch.context() as patch:
        patch.setattr(ip, "_draw_modal_png", lambda *args, **kwargs: pytest.fail("drawn again"))
        assert ip.render_item_modal_image(item, {}, max_width=400, max_height=300) == first

    _write_mat(tmp_path / "a.mat", seed=9)
    ip._clear_render_caches()
    changed = ip.render_item_modal_image(item, {}, max_width=400, max_height=300)
    assert changed != first

    ip.set_auto_contrast({"mode": "background", "below_db": 0, "above_db": 12})
    ip._clear_render_caches()
    assert ip.render_item_modal_image(item, {}, max_width=400, max_height=300) != changed


def test_a_stand_in_picture_is_not_kept_on_disk(tmp_path):
    item = {"mat_path": _write_mat(tmp_path / "a.mat"), "audio_path": str(tmp_path / "missing.wav")}
    ip.set_render_cache_options({"render_cache_dir": str(tmp_path / "renders"), "render_cache_mb": 64})

    ip.render_item_modal_image(item, GENERATED, max_width=400, max_height=300)

    assert not list((tmp_path / "renders").rglob("*.render"))


# --- work ahead never holds anyone up -------------------------------------

def test_background_work_waits_for_requests_and_runs_the_most_useful_first():
    renderer = BackgroundRenderer(1)
    ran = []
    with renderer.foreground():
        old, new = renderer.new_batch(), renderer.new_batch()
        renderer.submit("next page", lambda: ran.append("next page"), priority=3, batch=new)
        renderer.submit("old page", lambda: ran.append("old page"), priority=2, batch=old)
        renderer.submit("page 1", lambda: ran.append("page 1"), priority=2, batch=new)
        renderer.submit("page 2", lambda: ran.append("page 2"), priority=2, batch=new)
        renderer.submit("next clip", lambda: ran.append("next clip"), priority=0, batch=old)
        assert not renderer.submit("page 2", lambda: ran.append("page 2"), priority=2, batch=new)
        assert not renderer.wait_idle(0.1) and ran == []
    assert renderer.wait_idle(5)
    assert ran == ["next clip", "page 1", "page 2", "old page", "next page"]


def test_background_work_drops_the_least_useful_and_survives_errors():
    renderer = BackgroundRenderer(1, max_pending=2)
    ran = []
    with renderer.foreground():
        renderer.submit("broken", lambda: 1 / 0, priority=0)
        renderer.submit("later", lambda: ran.append("later"), priority=3)
        renderer.submit("soon", lambda: ran.append("soon"), priority=1)
    assert renderer.wait_idle(5) and ran == ["soon"]


# --- over the network -----------------------------------------------------

@pytest.fixture()
def client(tmp_path):
    app = create_app({"display": {}, "label": {"audio_folder": str(tmp_path)}, "verify": {}})
    set_audio_roots([str(tmp_path)])
    yield app.server.test_client()
    set_audio_roots([])


def test_unchanged_pictures_are_not_sent_again(tmp_path, client):
    url = build_item_image_request_src({"mat_path": _write_mat(tmp_path / "a.mat")}, cfg={})
    first = client.get(url)
    assert first.status_code == 200 and first.mimetype == "image/png"

    again = client.get(url, headers={"If-None-Match": first.headers["ETag"]})
    assert again.status_code == 304 and not again.data

    _write_mat(tmp_path / "a.mat", seed=4)
    assert client.get(url, headers={"If-None-Match": first.headers["ETag"]}).status_code == 200


def test_raw_levels_arrive_whole_when_reordered(tmp_path, client):
    item = {"mat_path": _write_mat(tmp_path / "a.mat")}
    url = build_modal_image_request_src(item, cfg={}).replace("/modal-image/", "/modal-data/") + "&tile_c0=10&tile_c1=200"
    plain = client.get(url)
    shuffled = client.get(url + "&enc=shuffle", headers={"Accept-Encoding": "gzip"})
    assert plain.headers["X-Spectrogram-Dtype"] == "float32-le"
    assert shuffled.headers["X-Spectrogram-Dtype"] == "float32-le-shuffled"
    data = gzip.decompress(shuffled.data)
    assert np.frombuffer(data, np.uint8).reshape(4, -1).T.tobytes() == plain.data
    assert len(shuffled.data) < len(plain.data)


def test_clip_image_list_and_drawing_ahead(tmp_path, client):
    source = build_modal_image_request_src(
        {"mat_path": _write_mat(tmp_path / "a.mat", 300.0, 900)}, cfg={}, max_width=640, max_height=512
    )
    sources_url = modal_image_sources_url(source, {})
    images = client.get(sources_url).get_json()["images"]
    assert len(images) > 1

    assert client.post("/modal-image-prepare", json={"urls": [sources_url, 7, "/etc/passwd"]}).status_code == 204
    assert ip.background_renderer.wait_idle(20)
    assert len(ip.image_cache) == len(images)
    assert all(client.get(url).status_code == 200 for url in images)
    assert client.post("/modal-image-prepare", json=["x"]).status_code == 400
    assert client.get("/modal-image-sources/nonsense?tile_s=1").get_json() == {"images": []}


def test_recordings_are_sent_untouched_and_parts_are_not_sent_twice(tmp_path, client):
    path = _write_audio(tmp_path / "a.wav")
    original = (tmp_path / "a.wav").read_bytes()
    url = f"/audio-file/{encode_audio_request(path)}"

    whole = client.get(url, headers={"Accept-Encoding": "gzip"})
    assert whole.data == original and "Content-Encoding" not in whole.headers
    part = client.get(url, headers={"Range": "bytes=100-1999"})
    assert part.status_code == 206 and part.data == original[100:2000]

    known = {"Range": "bytes=100-1999", "If-None-Match": part.headers["ETag"]}
    unchanged = client.get(url, headers=known)
    assert unchanged.status_code == 304 and not unchanged.data
    assert unchanged.headers["ETag"] == part.headers["ETag"]
    assert "max-age" in unchanged.headers["Cache-Control"]

    known["If-None-Match"] = '"another-version"'
    assert client.get(url, headers=known).data == original[100:2000]


def test_text_is_compressed_and_versioned_assets_are_kept():
    server = Flask(__name__)
    install_http_performance(server)
    text = "body { color: red; }\n" * 400
    server.add_url_rule("/assets/a.css", "css", lambda: (text, 200, {"Content-Type": "text/css", "ETag": '"v1"'}))
    server.add_url_rule("/pic", "pic", lambda: (text, 200, {"Content-Type": "image/png"}))
    server.add_url_rule("/small", "small", lambda: ("{}", 200, {"Content-Type": "application/json"}))
    client = server.test_client()

    packed = client.get("/assets/a.css?m=1766.5", headers={"Accept-Encoding": "gzip"})
    assert packed.headers["Content-Encoding"] == "gzip" and gzip.decompress(packed.data).decode() == text
    assert int(packed.headers["Content-Length"]) == len(packed.data)
    assert "immutable" in packed.headers["Cache-Control"] and "Accept-Encoding" in packed.headers["Vary"]
    plain = client.get("/assets/a.css")
    assert plain.data.decode() == text and "Content-Encoding" not in plain.headers
    assert "immutable" not in plain.headers.get("Cache-Control", "")
    assert "Content-Encoding" not in client.get("/pic", headers={"Accept-Encoding": "gzip"}).headers
    assert "Content-Encoding" not in client.get("/small", headers={"Accept-Encoding": "gzip"}).headers


def test_many_requests_at_once_get_the_same_picture(tmp_path, client):
    url = build_item_image_request_src({"audio_path": _write_audio(tmp_path / "a.wav")}, cfg=GENERATED)
    results = []
    threads = [threading.Thread(target=lambda: results.append(client.application.test_client().get(url).data)) for _ in range(6)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert len(results) == 6 and len(set(results)) == 1 and results[0].startswith(b"\x89PNG")
    assert urlsplit(url).path.startswith("/item-image/")
