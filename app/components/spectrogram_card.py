import os
from dash import html
import dash_bootstrap_components as dbc
from app.components.audio_player import create_audio_player
from app.components.label_attributes import render_label_attribute_chips
from app.components.note_editor import create_note_editor
from app.services.verification import (
    get_item_rejected_labels,
    get_latest_verification_label_sets,
    has_explicit_label_state,
)

_TRANSPARENT_IMAGE_SRC = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="


def _label_badges(labels, color="primary"):
    if not labels:
        return html.Div("No labels", className="text-muted small")
    return html.Div([
        dbc.Badge(label, color=color, className="me-1 mb-1", style={"font-size": "0.7em"})
        for label in labels
    ], style={"display": "flex", "flex-wrap": "wrap"})


def _ordered_unique_labels(labels):
    ordered = []
    seen = set()
    for label in labels or []:
        if not isinstance(label, str):
            continue
        normalized = label.strip()
        if not normalized or normalized in seen:
            continue
        ordered.append(normalized)
        seen.add(normalized)
    return ordered


def _has_pending_label_edits(annotations_data):
    if not isinstance(annotations_data, dict):
        return False
    return bool(annotations_data.get("pending_save") or annotations_data.get("needs_reverify"))


def _render_label_badges_with_delete(item_id, labels, item=None):
    labels = _ordered_unique_labels(labels or [])
    if not labels:
        return html.Div("No labels", className="text-muted small")

    badges = []
    for label in labels:
        target = f"{item_id}||{label}"
        badges.append(
            html.Div(
                [
                    html.Div(
                        [
                            html.Div([], className="verify-label-row-meta"),
                            html.Div(
                                [
                                    html.Button(
                                        "×",
                                        id={"type": "label-label-delete", "target": target},
                                        className="verify-inline-action verify-inline-action--reject",
                                        title=f"Delete: {label}",
                                        n_clicks=0,
                                    ),
                                ],
                                className="verify-inline-actions",
                            ),
                        ],
                        className="verify-label-row-header",
                    ),
                    html.Span(label, className="verify-label-text verify-label-text--multiline"),
                    render_label_attribute_chips(item or {}, label),
                ],
                id={"type": "label-label-badge", "target": target},
                className="verify-label-badge verify-label-badge--human-added verify-label-badge--row",
            )
        )
    return html.Div(badges, className="verify-badge-list")


def _render_label_badges_readonly(labels, item=None):
    labels = _ordered_unique_labels(labels or [])
    if not labels:
        return html.Div("No labels", className="text-muted small")

    badges = []
    for label in labels:
        badges.append(
            html.Div(
                [
                    html.Span(label, className="verify-label-text"),
                    render_label_attribute_chips(item or {}, label),
                ],
                className="verify-label-badge verify-label-badge--human-added",
            )
        )
    return html.Div(badges, className="verify-badge-list")


def _prediction_sources_by_label(predictions):
    sources = {}
    model_outputs = predictions.get("model_outputs") if isinstance(predictions, dict) else None
    if not isinstance(model_outputs, list):
        return sources
    for output in model_outputs:
        if not isinstance(output, dict):
            continue
        label = output.get("class_hierarchy")
        if not isinstance(label, str) or not label.strip():
            continue
        source = str(output.get("source") or "").strip().lower()
        if source in {"human_visual_review", "human_provisional", "manual_visual_review"}:
            sources[label.strip()] = "human-provisional"
    return sources


def _verify_badge_models(
    predicted_labels,
    accepted_labels,
    rejected_labels,
    assume_verified=False,
    prediction_sources=None,
):
    models = []
    predicted = _ordered_unique_labels(predicted_labels or [])
    accepted = _ordered_unique_labels(accepted_labels or [])
    rejected = _ordered_unique_labels(rejected_labels or [])
    accepted_set = set(accepted)
    rejected_set = set(rejected)
    predicted_set = set(predicted)

    for label in predicted:
        state = "model-unreviewed"
        if label in rejected_set:
            state = "model-rejected"
        elif label in accepted_set or (assume_verified and label not in rejected_set):
            state = "model-accepted"
        models.append(
            {
                "label": label,
                "source": (prediction_sources or {}).get(label, "model"),
                "state": state,
                "actions": "accept_reject",
            }
        )

    for label in accepted:
        if label in predicted_set:
            continue
        models.append(
            {
                "label": label,
                "source": "human",
                "state": "human-added",
                "actions": "delete",
            }
        )
    return models


def _render_verify_badges(
    item_id,
    item,
    predicted_labels,
    accepted_labels,
    rejected_labels,
    assume_verified=False,
    prediction_sources=None,
):
    models = _verify_badge_models(
        predicted_labels,
        accepted_labels,
        rejected_labels,
        assume_verified=assume_verified,
        prediction_sources=prediction_sources,
    )
    if not models:
        return html.Div("No labels", className="text-muted small")

    badges = []
    for model in models:
        label = model["label"]
        source = model["source"]
        state = model["state"]
        is_model = source == "model"
        is_human_provisional = source == "human-provisional"

        if is_model:
            icon = html.I(className="bi bi-robot verify-label-source-icon", title="Model-derived label")
        elif is_human_provisional:
            icon = html.I(
                className="bi bi-person-check-fill verify-label-source-icon",
                title="Human-provisional review label",
            )
        else:
            icon = html.I(className="bi bi-person-fill verify-label-source-icon", title="Human-added label")
        state_text = {
            "model-unreviewed": "provisional" if is_human_provisional else "unverified",
            "model-accepted": "accepted",
            "model-rejected": "rejected",
            "human-added": "",
        }.get(state, "")

        action_controls = None
        target = f"{item_id}||{label}"
        if model.get("actions") == "accept_reject":
            accept_disabled = state == "model-accepted"
            reject_disabled = state == "model-rejected"
            action_controls = html.Div(
                [
                    html.Button(
                        "✓",
                        id={"type": "verify-label-accept", "target": target},
                        className="verify-inline-action verify-inline-action--accept",
                        title=f"Accept: {label}",
                        n_clicks=0,
                        disabled=accept_disabled,
                    ),
                    html.Button(
                        "×",
                        id={"type": "verify-label-reject", "target": target},
                        className="verify-inline-action verify-inline-action--reject",
                        title=f"Reject: {label}",
                        n_clicks=0,
                        disabled=reject_disabled,
                    ),
                ],
                className="verify-inline-actions",
            )
        elif model.get("actions") == "delete":
            action_controls = html.Div(
                [
                    html.Button(
                        "×",
                        id={"type": "verify-label-delete", "target": target},
                        className="verify-inline-action verify-inline-action--reject",
                        title=f"Delete: {label}",
                        n_clicks=0,
                    ),
                ],
                className="verify-inline-actions",
            )

        badges.append(
            html.Div(
                [
                    html.Div(
                        [
                            html.Div(
                                [
                                    icon,
                                    html.Span(
                                        state_text,
                                        id={"type": "verify-label-state", "target": target},
                                        className="verify-label-state",
                                    ),
                                ],
                                className="verify-label-row-meta",
                            ),
                            action_controls,
                        ],
                        className="verify-label-row-header",
                    ),
                    html.Span(label, className="verify-label-text verify-label-text--multiline"),
                    render_label_attribute_chips(
                        item,
                        label,
                        include_model=is_model,
                        include_human=label in set(accepted_labels or []),
                    ),
                ],
                id={"type": "verify-label-badge", "target": target},
                className=(
                    f"verify-label-badge verify-label-badge--{state} "
                    f"verify-label-badge--{source} verify-label-badge--row"
                ),
            )
        )
    return html.Div(badges, className="verify-badge-list")


def create_verify_label_block_children(item_id, item, predicted_labels=None):
    predictions = item.get("predictions") or {}
    annotations_data = item.get("annotations") or {}
    predicted = _ordered_unique_labels(
        predicted_labels if predicted_labels is not None else predictions.get("labels", [])
    )
    verification_labels, _ = get_latest_verification_label_sets(item)
    explicit_label_state = has_explicit_label_state(annotations_data)
    annotation_labels = _ordered_unique_labels(annotations_data.get("labels", []))
    annotations = (
        annotation_labels
        if explicit_label_state
        else _ordered_unique_labels(annotation_labels or verification_labels)
    )
    ui_rejected = item.get("ui_rejected_labels")
    rejected = _ordered_unique_labels(
        ui_rejected if isinstance(ui_rejected, list) else get_item_rejected_labels(item)
    )
    has_pending_edits = _has_pending_label_edits(annotations_data)
    assume_verified = bool(annotations_data.get("verified")) and not has_pending_edits
    return [
        html.Small("Predictions / labels", className="text-muted mb-1 d-block"),
        _render_verify_badges(
            item_id,
            item,
            predicted,
            annotations,
            rejected,
            assume_verified=assume_verified,
            prediction_sources=_prediction_sources_by_label(predictions),
        ),
    ]


def create_label_label_block_children(item_id, item, labels):
    return [
        html.Small("Labels", className="text-muted mb-1 d-block"),
        _render_label_badges_with_delete(item_id, labels, item=item),
    ]


def _recommended_spectrogram_label(item):
    metadata = item.get("metadata") if isinstance(item, dict) else {}
    if not isinstance(metadata, dict):
        return None
    recommendation = metadata.get("recommended_spectrogram")
    if not isinstance(recommendation, dict):
        return None
    label = str(recommendation.get("label") or "").strip()
    if label:
        return label
    try:
        freq_min = float(recommendation["freq_min_hz"])
        freq_max = float(recommendation["freq_max_hz"])
    except (KeyError, TypeError, ValueError):
        return None
    return f"{freq_min:g}-{freq_max:g} Hz"


def _spectrogram_view(item_id, view, index):
    image_src = view.get("image_src")
    image_props = {
        "id": {
            "type": "spectrogram-image",
            "item_id": item_id,
            "range_id": str(view.get("id") or index),
        },
        "src": _TRANSPARENT_IMAGE_SRC,
        "alt": f"{view.get('label') or 'Spectrogram'} for {item_id}",
        "className": "spectrogram-image spectrogram-range-image",
        "data-src": image_src or "",
        "data-lazy-spectrogram": "true",
        "style": {"width": "100%", "cursor": "pointer"},
    }
    if view.get("modal_sources_url"):
        # Fetched when the pointer rests on the card (modal_preload.js).
        image_props["data-modal-sources"] = view["modal_sources_url"]
    image = (
        html.Img(**image_props)
        if image_src
        else html.Div("Image unavailable", className="spectrogram-range-unavailable")
    )
    return html.Section(
        [
            html.Div(
                [
                    html.Span(view.get("label") or "Spectrogram", className="spectrogram-range-title"),
                    html.Span(
                        view.get("frequency_label") or "",
                        className="spectrogram-range-frequency",
                    ),
                ],
                className="spectrogram-range-header",
            ),
            html.Div(
                image,
                className="spectrogram-image-container spectrogram-range-image-container",
                **{"data-item-id": item_id},
            ),
        ],
        className=(
            "spectrogram-range-section spectrogram-range-section--visible "
            f"spectrogram-range-accent-{index % 5}"
        ),
    )


def create_spectrogram_card(item: dict, image_src: str = None, mode: str = "label", image_views=None) -> dbc.Card:
    item_id = item.get("item_id") or os.path.basename(item.get("spectrogram_path", ""))
    audio_path = item.get("audio_path")

    predictions = item.get("predictions") or {}
    annotations_data = item.get("annotations") or {}
    note_text = annotations_data.get("notes", "") if isinstance(annotations_data.get("notes"), str) else ""
    predicted = _ordered_unique_labels(predictions.get("labels", []))
    verification_labels, _ = get_latest_verification_label_sets(item)
    explicit_label_state = has_explicit_label_state(annotations_data)
    annotation_labels = _ordered_unique_labels(annotations_data.get("labels", []))
    annotations = (
        annotation_labels
        if explicit_label_state
        else _ordered_unique_labels(annotation_labels or verification_labels)
    )
    ui_rejected = item.get("ui_rejected_labels")
    rejected = _ordered_unique_labels(
        ui_rejected if isinstance(ui_rejected, list) else get_item_rejected_labels(item)
    )
    has_pending_edits = _has_pending_label_edits(annotations_data)
    assume_verified = bool(annotations_data.get("verified")) and not has_pending_edits

    if not image_views:
        image_views = [
            {
                "id": "spectrogram",
                "label": "Spectrogram",
                "frequency_label": "",
                "image_src": image_src,
            }
        ]
    image = html.Div(
        [
            _spectrogram_view(item_id, view, index)
            for index, view in enumerate(image_views)
        ],
        className="spectrogram-range-stack",
    )

    # Add audio player
    audio_player = html.Div([
        html.Hr(className="my-3"),
        create_audio_player(audio_path, item_id, player_id=f"card-{hash(item_id) % 10000}")
    ]) if audio_path else None

    badges = []
    if mode == "verify":
        badges.append(
            html.Div(
                create_verify_label_block_children(item_id, item, predicted_labels=predicted),
                id={"type": "verify-label-block", "item_id": item_id},
            )
        )
    elif mode == "label":
        label_display = annotations if explicit_label_state else annotations or predicted
        badges.append(
            html.Div(
                create_label_label_block_children(item_id, item, label_display),
                id={"type": "label-label-block", "item_id": item_id},
            )
        )
    else:
        label_display = annotations if explicit_label_state else annotations or predicted
        badges.append(html.Div([
            html.Small("Labels", className="text-muted mb-1 d-block"),
            _render_label_badges_readonly(label_display, item=item),
        ]))

    actions = []
    if mode == "verify":
        actions = [
            dbc.Button(
                "Save",
                id={"type": "confirm-btn", "item_id": item_id},
                size="sm",
                color="success" if has_pending_edits else "secondary",
                disabled=not has_pending_edits,
                outline=not has_pending_edits,
            ),
            dbc.Button(
                "Edit labels",
                id={"type": "edit-btn", "item_id": item_id},
                size="sm",
                color="secondary",
            ),
        ]
    elif mode == "label":
        actions = [
            dbc.Button(
                "Save",
                id={"type": "label-save-btn", "item_id": item_id},
                size="sm",
                color="success" if has_pending_edits else "secondary",
                disabled=not has_pending_edits,
                outline=not has_pending_edits,
            ),
            dbc.Button("Edit labels", id={"type": "edit-btn", "item_id": item_id}, size="sm", color="secondary"),
        ]
    else:
        actions = []

    actions_block = html.Div(actions, className="mt-3 d-flex gap-2 flex-wrap") if actions else None
    recommended_label = _recommended_spectrogram_label(item) if mode == "verify" else None
    note_block = (
        create_note_editor(
            note_text,
            textarea_id={"type": "card-note-text", "item_id": item_id},
            button_id={"type": "card-note-apply", "item_id": item_id},
            scope="card",
        )
        if mode == "label"
        else None
    )

    return dbc.Card([
        dbc.CardHeader(html.Div([
            html.Span(item_id, className="fw-semibold small", style={"word-break": "break-all"}),
            (
                html.Small(
                    f"Recommended: {recommended_label}",
                    className="text-muted",
                )
                if recommended_label
                else None
            ),
        ], className="d-flex flex-column gap-1")),
        dbc.CardBody([
            image,
            audio_player,
            html.Div(badges, className="mt-3"),
            note_block,
            actions_block,
        ])
    ], className="spectrogram-card h-100")
