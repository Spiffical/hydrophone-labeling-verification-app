"""Modal audio display and persistence callbacks."""

from dash import ALL, Input, Output, State
from dash.exceptions import PreventUpdate

from app.utils.audio_settings import set_modal_amplification


def register_modal_audio_callbacks(app):
    """Register modal audio UI callbacks."""

    app.clientside_callback(
        """
        function(trigger) {
            if (window.dash_clientside && window.dash_clientside.namespace) {
                // Once the new players are in the page, so their audio starts loading
                // straight away; again a little later for any drawn after that.
                var start = window.dash_clientside.namespace.initializeAudioPlayers;
                requestAnimationFrame(function() { requestAnimationFrame(start); });
                setTimeout(start, 150);
            }
            return '';
        }
        """,
        Output("dummy-output-audio", "children"),
        [Input("label-grid", "children"),
         Input("verify-grid", "children"),
         Input("modal-audio-player", "children")],
        prevent_initial_call=True,
    )

    app.clientside_callback(
        """
        function(prevClicks, nextClicks, confirmClicks, editClicks, isOpen, modalItem, unsavedStore, currentItemId) {
            if (!isOpen) {
                return [false, true];
            }
            if (!modalItem || !modalItem.item_id) {
                return [false, true];
            }
            var dc = (window.dash_clientside || {});
            var ctx = dc.callback_context || {};
            var triggered = Array.isArray(ctx.triggered) && ctx.triggered.length ? ctx.triggered[0] : null;
            var propId = triggered && triggered.prop_id ? triggered.prop_id : '';
            if (!propId) {
                return [false, window.dash_clientside.no_update];
            }
            // With unsaved edits the move stops at the unsaved-changes prompt (modal_state.is_modal_dirty)
            // and nothing loads, so the busy overlay would stay over the clip after "Stay".
            var dirtyItem = unsavedStore && unsavedStore.dirty ? String(unsavedStore.item_id || '').trim() : null;
            var openItem = String(currentItemId || modalItem.item_id || '').trim();
            var navigating = propId === 'modal-nav-prev.n_clicks' || propId === 'modal-nav-next.n_clicks';
            if (navigating && dirtyItem !== null && (!dirtyItem || !openItem || dirtyItem === openItem)) {
                return [false, window.dash_clientside.no_update];
            }
            if (propId === 'modal-nav-prev.n_clicks') {
                if (typeof prevClicks === 'number' && prevClicks > 0) {
                    if (window.hydrophoneModalLifecycle) {
                        window.hydrophoneModalLifecycle.beginRender();
                    }
                    return [true, false];
                }
                return [false, window.dash_clientside.no_update];
            }
            if (propId === 'modal-nav-next.n_clicks') {
                if (typeof nextClicks === 'number' && nextClicks > 0) {
                    if (window.hydrophoneModalLifecycle) {
                        window.hydrophoneModalLifecycle.beginRender();
                    }
                    return [true, false];
                }
                return [false, window.dash_clientside.no_update];
            }
            if (propId.indexOf('modal-action-confirm') !== -1) {
                // Saving leaves the spectrogram as it is: no "Updating spectrogram" over it.
                return [window.dash_clientside.no_update, window.dash_clientside.no_update];
            }
            if (propId.indexOf('modal-action-edit') !== -1) {
                return [Array.isArray(editClicks) && editClicks.some(function(value) {
                    return typeof value === 'number' && value > 0;
                }), window.dash_clientside.no_update];
            }
            return [false, window.dash_clientside.no_update];
        }
        """,
        Output("modal-busy-store", "data", allow_duplicate=True),
        Output("modal-render-ready-store", "data", allow_duplicate=True),
        Input("modal-nav-prev", "n_clicks"),
        Input("modal-nav-next", "n_clicks"),
        Input({"type": "modal-action-confirm", "scope": ALL}, "n_clicks"),
        Input({"type": "modal-action-edit", "scope": ALL}, "n_clicks"),
        State("image-modal", "is_open"),
        State("modal-player-item-store", "data"),
        State("modal-unsaved-store", "data"),
        State("current-filename", "data"),
        prevent_initial_call=True,
    )

    # "Stay" in the unsaved-changes prompt keeps the open clip: no load is coming,
    # so nothing may stay covered by the busy overlay.
    app.clientside_callback(
        """
        function(stayClicks) {
            if (!stayClicks) {
                return [window.dash_clientside.no_update, window.dash_clientside.no_update];
            }
            return [false, true];
        }
        """,
        Output("modal-busy-store", "data", allow_duplicate=True),
        Output("modal-render-ready-store", "data", allow_duplicate=True),
        Input("unsaved-stay-btn", "n_clicks"),
        prevent_initial_call=True,
    )

    app.clientside_callback(
        """
        function(isBusy, renderReady) {
            var renderPending = renderReady === false;
            return [
                (isBusy || renderPending) ? {display: 'flex'} : {display: 'none'},
                {
                    height: '500px',
                    visibility: renderPending ? 'hidden' : 'visible'
                }
            ];
        }
        """,
        Output("modal-busy-overlay", "style"),
        Output("modal-image-graph", "style"),
        Input("modal-busy-store", "data"),
        Input("modal-render-ready-store", "data"),
    )

    @app.callback(
        Output("modal-player-pitch-display", "children"),
        Input("modal-player-pitch-slider", "value"),
        prevent_initial_call=True,
    )
    def update_modal_pitch_display(value):
        if value is None:
            raise PreventUpdate
        try:
            return f"{float(value):.2f}x"
        except (TypeError, ValueError):
            return "1.00x"

    @app.callback(
        Output("modal-player-eq-display", "children"),
        Input("modal-player-eq-20-slider", "value"),
        Input("modal-player-eq-40-slider", "value"),
        Input("modal-player-eq-80-slider", "value"),
        Input("modal-player-eq-160-slider", "value"),
        Input("modal-player-eq-315-slider", "value"),
        Input("modal-player-eq-630-slider", "value"),
        Input("modal-player-eq-1250-slider", "value"),
        Input("modal-player-eq-2500-slider", "value"),
        Input("modal-player-eq-5000-slider", "value"),
        Input("modal-player-eq-10000-slider", "value"),
        Input("modal-player-eq-16000-slider", "value"),
        Input("modal-player-visible-filter-toggle", "value"),
        prevent_initial_call=True,
    )
    def update_modal_eq_display(
        eq_20,
        eq_40,
        eq_80,
        eq_160,
        eq_315,
        eq_630,
        eq_1250,
        eq_2500,
        eq_5000,
        eq_10000,
        eq_16000,
        visible_filter,
    ):
        if _is_visible_filter_enabled(visible_filter):
            return "Visible-only: spectrogram window"
        return "Full-range EQ: 20 Hz to 16 kHz"

    @app.callback(
        Output("modal-player-gain-display", "children"),
        Input("modal-player-gain-slider", "value"),
        prevent_initial_call=True,
    )
    def update_modal_gain_display(value):
        if value is None:
            raise PreventUpdate
        try:
            return f"{float(value):.1f}x"
        except (TypeError, ValueError):
            return "1.0x"

    @app.callback(
        Output("modal-audio-settings-store", "data"),
        Input("modal-player-pitch-slider", "value"),
        Input("modal-player-eq-20-slider", "value"),
        Input("modal-player-eq-40-slider", "value"),
        Input("modal-player-eq-80-slider", "value"),
        Input("modal-player-eq-160-slider", "value"),
        Input("modal-player-eq-315-slider", "value"),
        Input("modal-player-eq-630-slider", "value"),
        Input("modal-player-eq-1250-slider", "value"),
        Input("modal-player-eq-2500-slider", "value"),
        Input("modal-player-eq-5000-slider", "value"),
        Input("modal-player-eq-10000-slider", "value"),
        Input("modal-player-eq-16000-slider", "value"),
        Input("modal-player-gain-slider", "value"),
        Input("modal-player-visible-filter-toggle", "value"),
        State("modal-audio-settings-store", "data"),
        prevent_initial_call=True,
    )
    def persist_modal_audio_settings(
        pitch,
        eq_20,
        eq_40,
        eq_80,
        eq_160,
        eq_315,
        eq_630,
        eq_1250,
        eq_2500,
        eq_5000,
        eq_10000,
        eq_16000,
        gain,
        visible_filter,
        current_settings,
    ):
        current_settings = current_settings or {
            "pitch": 1.0,
            "eq_20": 0.0,
            "eq_40": 0.0,
            "eq_80": 0.0,
            "eq_160": 0.0,
            "eq_315": 0.0,
            "eq_630": 0.0,
            "eq_1250": 0.0,
            "eq_2500": 0.0,
            "eq_5000": 0.0,
            "eq_10000": 0.0,
            "eq_16000": 0.0,
            "gain": 1.0,
            "visible_filter": False,
        }
        updated = dict(current_settings)
        changed = False

        if pitch is not None:
            try:
                pitch_value = float(pitch)
                if updated.get("pitch") != pitch_value:
                    updated["pitch"] = pitch_value
                    changed = True
            except (TypeError, ValueError):
                pass

        eq_inputs = {
            "eq_20": eq_20,
            "eq_40": eq_40,
            "eq_80": eq_80,
            "eq_160": eq_160,
            "eq_315": eq_315,
            "eq_630": eq_630,
            "eq_1250": eq_1250,
            "eq_2500": eq_2500,
            "eq_5000": eq_5000,
            "eq_10000": eq_10000,
            "eq_16000": eq_16000,
        }
        for eq_key, eq_input in eq_inputs.items():
            if eq_input is None:
                continue
            try:
                eq_value = max(-24.0, min(24.0, float(eq_input)))
                if updated.get(eq_key) != eq_value:
                    updated[eq_key] = eq_value
                    changed = True
            except (TypeError, ValueError):
                continue

        if gain is not None:
            gain_settings = set_modal_amplification(updated, gain)
            if gain_settings != updated:
                updated = gain_settings
                changed = True

        visible_filter_enabled = _is_visible_filter_enabled(visible_filter)
        if updated.get("visible_filter") != visible_filter_enabled:
            updated["visible_filter"] = visible_filter_enabled
            changed = True

        if not changed:
            raise PreventUpdate
        return updated

    app.clientside_callback(
        """
        function(is_open) {
            if (is_open === false || is_open === null) {
                document.querySelectorAll('audio[id$="-audio"]').forEach(function(audio) {
                    audio.pause();
                });
            }
            return window.dash_clientside.no_update;
        }
        """,
        Output("dummy-output", "data", allow_duplicate=True),
        Input("image-modal", "is_open"),
        prevent_initial_call=True,
    )


def _is_visible_filter_enabled(value):
    if isinstance(value, (list, tuple, set)):
        return "enabled" in value
    return bool(value)
