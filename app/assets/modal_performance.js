/* Keep heatmap arrays and embedded image bytes in the browser during edits. */
(function () {
  'use strict';

  const BROWSER_ONLY_META = ['preload_clips', 'prefetch_audio_urls', 'raster_palette'];

  function unchangedOrNext(previous, next) {
    return JSON.stringify(previous) === JSON.stringify(next)
      ? window.dash_clientside.no_update : next;
  }

  window.dash_clientside = Object.assign({}, window.dash_clientside, {
    modalPerformance: {
      figureContext: function (figure, itemId, previousContext, previousMeta) {
        const layout = (figure && figure.layout) || {};
        const contextLayout = {};
        // Overlay helpers need axis metadata, shapes and source annotations only.
        // Exclude templates, layout.images and all trace coordinate/matrix arrays.
        ['meta', 'shapes', 'annotations', 'xaxis', 'yaxis', 'editrevision', 'uirevision'].forEach(function (key) {
          if (layout[key] !== undefined) contextLayout[key] = layout[key];
        });
        // This context goes to the server with every edit; what only the browser
        // uses stays here (addresses to fetch early, the colours of a redraw).
        if (contextLayout.meta) {
          contextLayout.meta = Object.assign({}, contextLayout.meta);
          BROWSER_ONLY_META.forEach(function (key) { delete contextLayout.meta[key]; });
        }
        const context = {
          item_id: itemId || null,
          layout: contextLayout,
          data: ((figure && figure.data) || []).map(function (trace) {
            return { type: trace.type, name: trace.name };
          }),
        };
        const meta = { item_id: itemId || null, layout: { meta: contextLayout.meta || {} } };
        // Box edits must not reset display sliders or trigger their server callbacks.
        return [unchangedOrNext(previousContext, context), unchangedOrNext(previousMeta, meta)];
      },
    },
  });
}());
