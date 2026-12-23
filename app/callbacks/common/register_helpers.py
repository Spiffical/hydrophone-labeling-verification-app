"""Shared helper builders used by top-level callback registration."""

from dash import html
from dash.exceptions import PreventUpdate

from app.services.spectrogram_grid import (
    normalize_spectrogram_grid,
    spectrogram_grid_class,
)
from app.services.spectrogram_ranges import (
    config_for_spectrogram_range,
    format_frequency_range,
    resolve_clip_display,
    resolve_visible_spectrogram_ranges,
)
from app.utils.background_render import PRIORITY_THIS_PAGE, background_renderer
from app.utils.image_processing import (
    is_modal_prefetch_enabled,
    prefetch_modal_spectrogram_in_background,
)
from app.utils.image_utils import card_modal_sources_url, prepare_images_in_background


def build_require_complete_profile(*, is_profile_complete, profile_name_email, logger):
    def _require_complete_profile(profile, action_name):
        if is_profile_complete(profile):
            return
        logger.warning(
            "[PROFILE_REQUIRED] blocked_action=%s profile=%s",
            action_name,
            {"name": profile_name_email(profile)[0], "email": profile_name_email(profile)[1]},
        )
        raise PreventUpdate

    return _require_complete_profile


def _card_image_views(item, cfg, spectrogram_ranges, *, get_item_image_src, y_axis_min_hz, y_axis_max_hz, **display):
    """The pictures on a clip's card: one per visible range, else one."""
    image_views = []
    for range_spec in resolve_visible_spectrogram_ranges(item, cfg, spectrogram_ranges):
        range_cfg = (
            cfg
            if range_spec["id"] == "configured-range"
            else config_for_spectrogram_range(cfg, range_spec)
        )
        image_views.append(
            {
                "id": range_spec["id"],
                "label": range_spec["label"],
                "frequency_label": format_frequency_range(
                    range_spec["freq_min_hz"],
                    range_spec["freq_max_hz"],
                ),
                "image_src": get_item_image_src(
                    item,
                    y_axis_min_hz=range_spec["freq_min_hz"],
                    y_axis_max_hz=range_spec["freq_max_hz"],
                    cfg=range_cfg,
                    **display,
                ),
            }
        )
    if image_views:
        return image_views
    return [
        {
            "id": "spectrogram",
            "label": "Spectrogram",
            "frequency_label": "",
            "image_src": get_item_image_src(
                item, y_axis_min_hz=y_axis_min_hz, y_axis_max_hz=y_axis_max_hz, cfg=cfg, **display
            ),
        }
    ]


def _card_modal_sources_url(item, cfg, spectrogram_ranges, *, y_axis_min_hz, y_axis_max_hz, **display):
    """Where the images of the modal view a card opens are listed."""
    clip_cfg, clip_min_hz, clip_max_hz = resolve_clip_display(
        item, cfg, spectrogram_ranges, y_axis_min_hz, y_axis_max_hz
    )
    return card_modal_sources_url(
        item, cfg=clip_cfg, y_axis_min_hz=clip_min_hz, y_axis_max_hz=clip_max_hz, **display
    )


def build_grid(
    items,
    mode,
    colormap,
    y_axis_scale,
    y_axis_min_hz,
    y_axis_max_hz,
    color_min,
    color_max,
    items_per_page,
    cfg=None,
    spectrogram_ranges=None,
    *,
    empty_message="No items loaded.",
    get_item_image_src,
    create_spectrogram_card,
):
    if not items:
        return [html.Div(empty_message, className="text-muted text-center p-4")]

    grid = []
    grid_layout = normalize_spectrogram_grid(cfg)
    limit = min(items_per_page, len(items))
    display = {
        "colormap": colormap,
        "y_axis_scale": y_axis_scale,
        "y_axis_min_hz": y_axis_min_hz,
        "y_axis_max_hz": y_axis_max_hz,
        "color_min": color_min,
        "color_max": color_max,
    }
    for item in items[:limit]:
        image_views = _card_image_views(
            item, cfg, spectrogram_ranges, get_item_image_src=get_item_image_src, **display
        )
        if is_modal_prefetch_enabled(cfg):
            # Any of a card's pictures opens the same modal view.
            image_views[0]["modal_sources_url"] = _card_modal_sources_url(
                item, cfg, spectrogram_ranges, **display
            )
        card = create_spectrogram_card(
            item,
            image_src=image_views[0]["image_src"],
            image_views=image_views,
            mode=mode,
        )
        column = html.Div(card, className="spectrogram-card-grid-cell")
        if item.get("item_id"):
            column.id = {"type": "spectrogram-card-column", "mode": mode, "item_id": item["item_id"]}
        grid.append(column)

    return html.Div(
        grid,
        className=spectrogram_grid_class(grid_layout["columns"]),
        style={"--spectrogram-grid-columns": str(grid_layout["columns"])},
    )


def prepare_page_in_background(
    items,
    cfg,
    spectrogram_ranges=None,
    *,
    get_item_image_src,
    images=True,
    modal=True,
    priority=PRIORITY_THIS_PAGE,
    **display,
):
    """Draw these clips' cards while nobody is waiting for a picture, from the
    same addresses the cards will ask for."""
    submitted = 0
    batch = background_renderer.new_batch()
    for item in items or []:
        if images:
            views = _card_image_views(
                item, cfg, spectrogram_ranges, get_item_image_src=get_item_image_src, **display
            )
            submitted += prepare_images_in_background(
                [view["image_src"] for view in views], priority=priority, batch=batch
            )
        if modal and not _card_modal_sources_url(item, cfg, spectrogram_ranges, **display):
            # Otherwise the browser asks for its modal images (modal_preload.js),
            # as only it knows the size they are shown at.
            clip_cfg, clip_min_hz, clip_max_hz = resolve_clip_display(
                item, cfg, spectrogram_ranges, display["y_axis_min_hz"], display["y_axis_max_hz"]
            )
            submitted += prefetch_modal_spectrogram_in_background(
                item,
                clip_cfg,
                y_axis_min_hz=clip_min_hz,
                y_axis_max_hz=clip_max_hz,
                priority=priority,
                batch=batch,
            )
    return submitted


def build_persist_modal_item_before_exit(
    *,
    persist_modal_item_before_exit_service,
    require_complete_profile,
    profile_actor,
):
    def _persist_modal_item_before_exit(
        mode,
        item_id,
        label_data,
        verify_data,
        explore_data,
        thresholds,
        profile,
        bbox_store,
        label_output_path,
        cfg,
    ):
        return persist_modal_item_before_exit_service(
            mode,
            item_id,
            label_data,
            verify_data,
            explore_data,
            thresholds,
            profile,
            bbox_store,
            label_output_path,
            cfg,
            require_complete_profile=require_complete_profile,
            profile_actor=profile_actor,
        )

    return _persist_modal_item_before_exit
