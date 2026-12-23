(function () {
  const matrixCache = new Map();
  const renderState = {
    sequence: 0,
    activeObjectUrls: [],
  };
  const rasterPreviewState = {
    generation: 0,
    active: false,
    pending: null,
  };

  function noUpdate() {
    return (window.dash_clientside || {}).no_update;
  }

  function numeric(value) {
    if (value === null || value === undefined || value === '') {
      return null;
    }
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }

  function triggeredId() {
    const context = (window.dash_clientside || {}).callback_context;
    return context && context.triggered_id;
  }

  // Whether the clip figure on screen was drawn with this colormap and y-axis scale.
  function drawnWith(figure, colormap, yAxisScale) {
    const layout = figure && figure.layout;
    const meta = layout && layout.meta;
    if (!meta || !meta.modal_item_id || !meta.display_colormap) {
      return false;
    }
    const drawnScale = layout.yaxis && layout.yaxis.type === 'log' ? 'log' : 'linear';
    return meta.display_colormap === colormap && drawnScale === (yAxisScale || 'linear');
  }

  // "Updating spectrogram" while the server redraws the clip for a new colormap or y-axis
  // scale; finishLoading clears it once the redrawn figure is in. Opening or moving to a
  // clip sets both toggles too, in the same answer as a figure already drawn with them, and
  // no redraw follows (update_modal_view skips it): an overlay set then, after the figure's
  // own finishLoading, would never be cleared.
  function startViewRefresh(colormap, yAxisScale, figure) {
    const trigger = triggeredId();
    if (trigger !== 'modal-colormap-toggle' && trigger !== 'modal-y-axis-toggle') {
      return [noUpdate(), noUpdate()];
    }
    if (drawnWith(figure, colormap, yAxisScale)) {
      return [noUpdate(), noUpdate()];
    }
    cancelRasterPreviews();
    renderState.sequence += 1;
    if (window.hydrophoneModalLifecycle) {
      window.hydrophoneModalLifecycle.beginRender();
    }
    return [true, false];
  }

  function modeValue(mode, labelValue, verifyValue, exploreValue) {
    if (mode === 'verify') return verifyValue;
    if (mode === 'explore') return exploreValue;
    return labelValue;
  }

  function cloneFigure(figure) {
    const data = Array.isArray(figure.data) ? figure.data.slice() : [];
    if (data.length) {
      data[0] = Object.assign({}, data[0]);
    }
    return Object.assign({}, figure, {
      data,
      layout: Object.assign({}, figure.layout || {}, {
        meta: Object.assign({}, (figure.layout || {}).meta || {}),
        xaxis: Object.assign({}, (figure.layout || {}).xaxis || {}),
        yaxis: Object.assign({}, (figure.layout || {}).yaxis || {}),
        images: Array.isArray((figure.layout || {}).images)
          ? figure.layout.images.map((entry) => Object.assign({}, entry))
          : [],
      }),
    });
  }

  function resolveFrequencyWindow(meta, yAxisScale, requestedMin, requestedMax) {
    const dataMax = numeric(meta.data_y_max_hz) || 1.0;
    const dataMin = yAxisScale === 'log'
      ? (numeric(meta.positive_y_min_hz) || 0.001)
      : (numeric(meta.data_y_min_hz) || 0.0);
    let lower = numeric(requestedMin);
    let upper = numeric(requestedMax);
    lower = Math.max(dataMin, Math.min(dataMax, lower === null ? dataMin : lower));
    upper = Math.max(dataMin, Math.min(dataMax, upper === null ? dataMax : upper));
    if (upper <= lower) {
      lower = dataMin;
      upper = dataMax;
    }
    if (upper <= lower) {
      upper = yAxisScale === 'log' ? lower * 10.0 : lower + 1.0;
    }
    return [lower, upper];
  }

  function resolveContrast(meta, requestedMin, requestedMax) {
    const autoMin = numeric(meta.auto_color_min) || 0.0;
    const autoMax = numeric(meta.auto_color_max) || (autoMin + 1.0);
    let lower = numeric(requestedMin);
    let upper = numeric(requestedMax);
    lower = lower === null ? autoMin : lower;
    upper = upper === null ? autoMax : upper;
    if (upper <= lower) {
      lower = autoMin;
      upper = autoMax;
    }
    if (upper <= lower) {
      upper = lower + 1.0;
    }
    return [lower, upper];
  }

  function applyFrequencyWindow(figure, yAxisScale, lowerHz, upperHz) {
    const meta = figure.layout.meta;
    const yToHz = numeric(meta.y_to_hz) || 1.0;
    const lowerPlot = lowerHz / yToHz;
    const upperPlot = upperHz / yToHz;
    figure.layout.yaxis.type = yAxisScale === 'log' ? 'log' : 'linear';
    figure.layout.yaxis.range = yAxisScale === 'log'
      ? [Math.log10(lowerPlot), Math.log10(upperPlot)]
      : [lowerPlot, upperPlot];
    meta.display_y_min_hz = lowerHz;
    meta.display_y_max_hz = upperHz;
    meta.y_min = lowerPlot;
    meta.y_max = upperPlot;
    meta.local_display_update_sequence = renderState.sequence;
  }

  // Values sent with their first bytes together, then the second ones and so on
  // (smaller once compressed), put back in order.
  function unshuffle(buffer) {
    const bytes = new Uint8Array(buffer);
    const count = bytes.length / 4;
    const ordered = new Uint8Array(bytes.length);
    for (let plane = 0; plane < 4; plane += 1) {
      const offset = plane * count;
      for (let index = 0, target = plane; index < count; index += 1, target += 4) {
        ordered[target] = bytes[offset + index];
      }
    }
    return ordered.buffer;
  }

  let holdCount = 0;

  // ``background``: fetched in case it is needed, and dropped when another clip opens.
  function loadMatrix(url, background) {
    if (!url) {
      return Promise.reject(new Error('No modal spectrogram data URL is available.'));
    }
    const known = matrixCache.get(url);
    if (known) {
      if (!background) known.wanted = true;
      return known.promise;
    }
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const entry = { wanted: !background, loaded: false, controller };
    const preloader = window.hydrophonePreload;
    let holdName = null;
    if (!background && preloader) {
      holdCount += 1;
      holdName = `spectrogram-data-${holdCount}`;
      preloader.hold(holdName);
    }
    const separator = url.indexOf('?') === -1 ? '?' : '&';
    entry.promise = fetch(`${url}${separator}enc=shuffle`, {
      credentials: 'same-origin',
      cache: 'force-cache',
      priority: background ? 'low' : 'auto',
      signal: controller ? controller.signal : undefined,
    })
      .then((response) => {
        if (!response.ok) {
          throw new Error(`Modal data request failed with HTTP ${response.status}.`);
        }
        const rows = Number(response.headers.get('X-Spectrogram-Rows'));
        const columns = Number(response.headers.get('X-Spectrogram-Columns'));
        const shuffled = response.headers.get('X-Spectrogram-Dtype') === 'float32-le-shuffled';
        return response.arrayBuffer().then((buffer) => {
          if (!rows || !columns || buffer.byteLength !== rows * columns * 4) {
            throw new Error('Modal spectrogram data response has an invalid shape.');
          }
          entry.loaded = true;
          return { rows, columns, values: new Float32Array(shuffled ? unshuffle(buffer) : buffer) };
        });
      })
      .catch((error) => {
        if (matrixCache.get(url) === entry) matrixCache.delete(url);
        throw error;
      })
      .finally(() => {
        if (holdName) preloader.release(holdName);
      });
    matrixCache.set(url, entry);
    while (matrixCache.size > 24) {
      const oldestKey = matrixCache.keys().next().value;
      if (oldestKey !== url) matrixCache.delete(oldestKey);
      else break;
    }
    return entry.promise;
  }

  function cancelContrastPreload() {
    matrixCache.forEach((entry, url) => {
      if (!entry.wanted && !entry.loaded && entry.controller) {
        matrixCache.delete(url);
        entry.controller.abort();
      }
    });
  }

  // The levels behind the clip on screen, so the contrast control answers at once.
  function preloadContrast(meta, current) {
    const tiles = Array.isArray(meta && meta.raster_tiles) ? meta.raster_tiles : [];
    if (!meta || !meta.modal_data_url || !tiles.length || tiles.length > 6) {
      return Promise.resolve();
    }
    return tiles.reduce((previous, tile) => previous.then(() => (
      !current || current() ? loadMatrix(tileDataUrl(meta.modal_data_url, tile), true) : null
    )), Promise.resolve());
  }

  function renderMatrix(matrix, palette, paletteMode, zmin, zmax) {
    const canvas = document.createElement('canvas');
    canvas.width = matrix.columns;
    canvas.height = matrix.rows;
    const context = canvas.getContext('2d', { alpha: true });
    const image = context.createImageData(matrix.columns, matrix.rows);
    const output = image.data;
    const colors = Array.isArray(palette) && palette.length ? palette : [[0, 0, 0], [255, 255, 255]];
    const span = Math.max(1e-9, zmax - zmin);
    const lastColor = colors.length - 1;

    for (let targetRow = 0; targetRow < matrix.rows; targetRow += 1) {
      const sourceRow = matrix.rows - targetRow - 1;
      let sourceIndex = sourceRow * matrix.columns;
      let targetIndex = targetRow * matrix.columns * 4;
      for (let column = 0; column < matrix.columns; column += 1) {
        const value = matrix.values[sourceIndex];
        if (!Number.isFinite(value)) {
          output[targetIndex + 3] = 0;
        } else {
          const normalized = Math.max(0.0, Math.min(1.0, (value - zmin) / span));
          if (paletteMode === 'listed') {
            const color = colors[Math.min(lastColor, Math.floor(normalized * colors.length))];
            output[targetIndex] = color[0];
            output[targetIndex + 1] = color[1];
            output[targetIndex + 2] = color[2];
          } else {
            const palettePosition = normalized * lastColor;
            const lowerIndex = Math.floor(palettePosition);
            const upperIndex = Math.min(lastColor, lowerIndex + 1);
            const fraction = palettePosition - lowerIndex;
            const lowerColor = colors[lowerIndex];
            const upperColor = colors[upperIndex];
            output[targetIndex] = Math.round(lowerColor[0] + ((upperColor[0] - lowerColor[0]) * fraction));
            output[targetIndex + 1] = Math.round(lowerColor[1] + ((upperColor[1] - lowerColor[1]) * fraction));
            output[targetIndex + 2] = Math.round(lowerColor[2] + ((upperColor[2] - lowerColor[2]) * fraction));
          }
          output[targetIndex + 3] = 255;
        }
        sourceIndex += 1;
        targetIndex += 4;
      }
    }
    context.putImageData(image, 0, 0);
    return new Promise((resolve, reject) => {
      canvas.toBlob((blob) => {
        if (!blob) {
          reject(new Error('Could not encode the modal spectrogram image.'));
          return;
        }
        resolve(URL.createObjectURL(blob));
      }, 'image/png');
    });
  }

  function tileDataUrl(baseUrl, tile) {
    if (!tile || !baseUrl) return baseUrl;
    const separator = baseUrl.indexOf('?') === -1 ? '?' : '&';
    return `${baseUrl}${separator}tile_r0=${tile.row_start}&tile_r1=${tile.row_end}`
      + `&tile_c0=${tile.column_start}&tile_c1=${tile.column_end}`;
  }

  function viewportDataUrl(baseUrl, crop) {
    const target = new URL(baseUrl, window.location.href);
    target.searchParams.set('tile_r0', String(crop.rowStart));
    target.searchParams.set('tile_r1', String(crop.rowEnd));
    target.searchParams.set('tile_c0', String(crop.columnStart));
    target.searchParams.set('tile_c1', String(crop.columnEnd));
    target.searchParams.set('mw', String(crop.width));
    target.searchParams.set('mh', String(crop.height));
    return `${target.pathname}${target.search}`;
  }

  function renderViewport(meta, crop) {
    if (!meta || !meta.modal_data_url) {
      return Promise.reject(new Error('No modal spectrogram data URL is available.'));
    }
    const zmin = numeric(meta.display_color_min);
    const zmax = numeric(meta.display_color_max);
    if (zmin === null || zmax === null || zmax <= zmin) {
      return Promise.reject(new Error('The modal spectrogram contrast range is invalid.'));
    }
    return loadMatrix(viewportDataUrl(meta.modal_data_url, crop))
      .then((matrix) => renderMatrix(
        matrix,
        meta.raster_palette,
        meta.raster_palette_mode,
        zmin,
        zmax,
      ));
  }

  function renderRasterTiles(meta, zmin, zmax, shouldContinue) {
    const tiles = Array.isArray(meta.raster_tiles) && meta.raster_tiles.length
      ? meta.raster_tiles
      : [null];
    const objectUrls = [];
    let sequence = Promise.resolve();
    tiles.forEach((tile) => {
      sequence = sequence
        .then(() => {
          if (shouldContinue && !shouldContinue()) {
            const error = new Error('Modal raster render superseded.');
            error.superseded = true;
            throw error;
          }
          return loadMatrix(tileDataUrl(meta.modal_data_url, tile));
        })
        .then((matrix) => renderMatrix(
          matrix,
          meta.raster_palette,
          meta.raster_palette_mode,
          zmin,
          zmax,
        ))
        .then((objectUrl) => {
          objectUrls.push(objectUrl);
        });
    });
    return sequence
      .then(() => objectUrls)
      .catch((error) => {
        objectUrls.forEach((url) => URL.revokeObjectURL(url));
        throw error;
      });
  }

  function activateRasterObjectUrls(objectUrls) {
    const previousUrls = renderState.activeObjectUrls;
    renderState.activeObjectUrls = objectUrls.slice();
    if (previousUrls.length) {
      window.setTimeout(() => previousUrls.forEach((url) => URL.revokeObjectURL(url)), 5000);
    }
  }

  function cancelRasterPreviews() {
    rasterPreviewState.generation += 1;
    rasterPreviewState.pending = null;
  }

  // The zoom crop drawn over the clip's image (modal_lifecycle_clientside.js)
  // is not one of the clip's images: recolouring leaves it out and hides it,
  // and it is drawn again in the new colours.
  const ZOOM_DETAIL = '__zoom_detail__';

  function ownImageIndices(images) {
    return (Array.isArray(images) ? images : [])
      .map((image, index) => (image && image.name === ZOOM_DETAIL ? -1 : index))
      .filter((index) => index >= 0);
  }

  function applyRasterPreviewToPlot(objectUrls, zmin, zmax, localSequence) {
    const graph = document.querySelector('#modal-image-graph .js-plotly-plot');
    if (!graph || !window.Plotly || !graph.layout || !Array.isArray(graph.layout.images)) {
      objectUrls.forEach((url) => URL.revokeObjectURL(url));
      return;
    }
    const own = ownImageIndices(graph.layout.images);
    if (objectUrls.length !== own.length) {
      objectUrls.forEach((url) => URL.revokeObjectURL(url));
      return;
    }
    activateRasterObjectUrls(objectUrls);
    if (graph.layout.meta) {
      graph.layout.meta.display_color_min = zmin;
      graph.layout.meta.display_color_max = zmax;
      graph.layout.meta.local_display_update_sequence = localSequence;
    }
    if (graph.data && graph.data.length) {
      graph.data[0].zmin = zmin;
      graph.data[0].zmax = zmax;
    }
    const imageUpdates = {};
    objectUrls.forEach((url, index) => {
      imageUpdates[`images[${own[index]}].source`] = url;
    });
    graph.layout.images.forEach((image, index) => {
      if (image && image.name === ZOOM_DETAIL) imageUpdates[`images[${index}].visible`] = false;
    });
    window.Plotly.relayout(graph, imageUpdates);
    window.Plotly.restyle(graph, { zmin: [zmin], zmax: [zmax] }, [0]);
  }

  function drainRasterPreviewQueue() {
    if (rasterPreviewState.active || !rasterPreviewState.pending) return;
    const job = rasterPreviewState.pending;
    rasterPreviewState.pending = null;
    rasterPreviewState.active = true;
    renderRasterTiles(
      job.meta,
      job.zmin,
      job.zmax,
      () => job.generation === rasterPreviewState.generation,
    )
      .then((objectUrls) => {
        if (job.generation !== rasterPreviewState.generation) {
          objectUrls.forEach((url) => URL.revokeObjectURL(url));
          return;
        }
        applyRasterPreviewToPlot(
          objectUrls,
          job.zmin,
          job.zmax,
          job.localSequence,
        );
      })
      .catch((error) => {
        if (job.generation === rasterPreviewState.generation && !error.superseded) {
          console.warn('[modal-display] browser preview recolor failed', error);
        }
      })
      .finally(() => {
        rasterPreviewState.active = false;
        drainRasterPreviewQueue();
      });
  }

  function queueRasterPreview(meta, zmin, zmax) {
    rasterPreviewState.generation += 1;
    rasterPreviewState.pending = {
      generation: rasterPreviewState.generation,
      localSequence: ++renderState.sequence,
      meta,
      zmin,
      zmax,
    };
    drainRasterPreviewQueue();
  }

  // Whether the plot shows this clip recoloured by the contrast slider, with
  // the figure itself still as it was.
  function previewShown(figure) {
    const graph = document.querySelector('#modal-image-graph .js-plotly-plot');
    const layout = graph && graph.layout;
    if (!layout || !layout.meta || layout.meta.modal_item_id !== figure.layout.meta.modal_item_id) {
      return false;
    }
    const sources = (images) => ownImageIndices(images).map((index) => images[index].source).join('\n');
    return sources(layout.images) !== sources(figure.layout.images);
  }

  // Opening a clip sets the slider to the clip's own levels, rounded to 0.01 dB.
  // That is not a drag: the picture on screen has them already, so there is
  // nothing to fetch or draw.
  function alreadyShown(meta, contrast) {
    if (rasterPreviewState.active || rasterPreviewState.pending) return false;
    const graph = document.querySelector('#modal-image-graph .js-plotly-plot');
    const onScreen = graph && graph.layout && graph.layout.meta;
    const current = onScreen && onScreen.modal_item_id === meta.modal_item_id ? onScreen : meta;
    const shownMin = numeric(current.display_color_min);
    const shownMax = numeric(current.display_color_max);
    return shownMin !== null && shownMax !== null
      && Math.abs(shownMin - contrast[0]) <= 0.0051
      && Math.abs(shownMax - contrast[1]) <= 0.0051;
  }

  function sameWindow(axis, other) {
    const from = axis && axis.range;
    const to = other && other.range;
    return Array.isArray(from) && Array.isArray(to) && from.length === to.length
      && from.every((value, index) => Math.abs(Number(value) - Number(to[index])) <= 1e-9);
  }

  function updateTraceContrast(figure, zmin, zmax) {
    if (!figure.data.length) return;
    figure.data[0].zmin = zmin;
    figure.data[0].zmax = zmax;
    if (Array.isArray(figure.data[0].z) && figure.data[0].z.length === 1) {
      figure.data[0].z = [[zmin, zmax]];
    }
    figure.layout.meta.display_color_min = zmin;
    figure.layout.meta.display_color_max = zmax;
    figure.layout.meta.local_display_update_sequence = renderState.sequence;
  }

  function recolorRaster(figure, zmin, zmax, sequence) {
    const meta = figure.layout.meta;
    return renderRasterTiles(
      meta,
      zmin,
      zmax,
      () => sequence === renderState.sequence,
    )
      .then((objectUrls) => {
        if (sequence !== renderState.sequence) {
          objectUrls.forEach((url) => URL.revokeObjectURL(url));
          return noUpdate();
        }
        const own = ownImageIndices(figure.layout.images);
        if (objectUrls.length !== own.length) {
          objectUrls.forEach((url) => URL.revokeObjectURL(url));
          return noUpdate();
        }
        activateRasterObjectUrls(objectUrls);
        objectUrls.forEach((url, index) => {
          figure.layout.images[own[index]].source = url;
        });
        figure.layout.images.forEach((image) => {
          if (image && image.name === ZOOM_DETAIL) image.visible = false;
        });
        updateTraceContrast(figure, zmin, zmax);
        return figure;
      })
      .catch((error) => {
        if (sequence === renderState.sequence && !error.superseded) {
          console.warn('[modal-display] browser recolor failed', error);
        }
        return noUpdate();
      });
  }

  function updateCommitted(
    _colormap,
    yAxisScale,
    modalColorMin,
    modalColorMax,
    labelYMin,
    labelYMax,
    verifyYMin,
    verifyYMax,
    exploreYMin,
    exploreYMax,
    labelColorMin,
    labelColorMax,
    verifyColorMin,
    verifyColorMax,
    exploreColorMin,
    exploreColorMax,
    mode,
    figure
  ) {
    if (!figure || !figure.layout || !figure.layout.meta) return noUpdate();
    const trigger = triggeredId();
    if (trigger === 'modal-colormap-toggle' || trigger === 'modal-y-axis-toggle') {
      return noUpdate();
    }

    const meta = figure.layout.meta;
    const isRaster = meta.transport_mode === 'full_resolution_lossless_png';
    const currentScale = figure.layout.yaxis && figure.layout.yaxis.type === 'log' ? 'log' : 'linear';
    if (currentScale !== yAxisScale) return noUpdate();
    if (!isRaster && !['float32', 'float64'].includes(meta.transport_mode)) return noUpdate();
    const sequence = ++renderState.sequence;
    if (isRaster) cancelRasterPreviews();

    // The band the page gave this spectrogram: its visible range, or the
    // page's frequency window for spectrogram files made beforehand.
    const metaPageYMin = numeric(meta.page_display_y_min_hz);
    const metaPageYMax = numeric(meta.page_display_y_max_hz);
    const requestedYMin = metaPageYMin === null
      ? modeValue(mode, labelYMin, verifyYMin, exploreYMin)
      : metaPageYMin;
    const requestedYMax = metaPageYMax === null
      ? modeValue(mode, labelYMax, verifyYMax, exploreYMax)
      : metaPageYMax;

    const useInheritedContrast = numeric(modalColorMin) === null && numeric(modalColorMax) === null;
    const metaPageColorMin = numeric(meta.page_display_color_min);
    const metaPageColorMax = numeric(meta.page_display_color_max);
    const requestedColorMin = useInheritedContrast
      ? (metaPageColorMin === null
        ? modeValue(mode, labelColorMin, verifyColorMin, exploreColorMin)
        : metaPageColorMin)
      : modalColorMin;
    const requestedColorMax = useInheritedContrast
      ? (metaPageColorMax === null
        ? modeValue(mode, labelColorMax, verifyColorMax, exploreColorMax)
        : metaPageColorMax)
      : modalColorMax;

    const frequency = resolveFrequencyWindow(meta, yAxisScale, requestedYMin, requestedYMax);
    const contrast = resolveContrast(meta, requestedColorMin, requestedColorMax);
    const updated = cloneFigure(figure);
    applyFrequencyWindow(updated, yAxisScale, frequency[0], frequency[1]);

    const contrastChanged = (
      Math.abs((numeric(meta.display_color_min) || 0) - contrast[0]) > 1e-6 ||
      Math.abs((numeric(meta.display_color_max) || 0) - contrast[1]) > 1e-6
    );
    const isContrastCommit = (
      trigger === 'modal-colorbar-min-input' || trigger === 'modal-colorbar-max-input'
    );
    if (isRaster && !contrastChanged && !previewShown(figure)) {
      // Opening a clip fills in its contrast fields, which is no change: the
      // server's picture already has these colours.
      return sameWindow(figure.layout.yaxis, updated.layout.yaxis) ? noUpdate() : updated;
    }
    if (!contrastChanged && !(isRaster && isContrastCommit)) return updated;

    if (!isRaster) {
      updateTraceContrast(updated, contrast[0], contrast[1]);
      return updated;
    }
    return new Promise((resolve) => window.setTimeout(resolve, 35))
      .then(() => {
        if (sequence !== renderState.sequence) return noUpdate();
        return recolorRaster(updated, contrast[0], contrast[1], sequence);
      });
  }

  function previewContrast(colorDragValue, yAxisScale, figure) {
    if (!figure || !figure.layout || !figure.layout.meta) return noUpdate();
    if (!Array.isArray(colorDragValue) || colorDragValue.length !== 2) return noUpdate();
    const meta = figure.layout.meta;
    const isRaster = meta.transport_mode === 'full_resolution_lossless_png';
    const currentScale = figure.layout.yaxis && figure.layout.yaxis.type === 'log' ? 'log' : 'linear';
    if (currentScale !== yAxisScale) return noUpdate();
    if (!isRaster && !['float32', 'float64'].includes(meta.transport_mode)) return noUpdate();

    const contrast = resolveContrast(meta, colorDragValue[0], colorDragValue[1]);
    if (!isRaster) {
      renderState.sequence += 1;
      const updated = cloneFigure(figure);
      updateTraceContrast(updated, contrast[0], contrast[1]);
      return updated;
    }
    if (alreadyShown(meta, contrast)) return noUpdate();
    queueRasterPreview(meta, contrast[0], contrast[1]);
    return noUpdate();
  }

  function commitRasterPreview(colorValue, colormap, yAxisScale, figure) {
    if (!figure || !figure.layout || !figure.layout.meta) return noUpdate();
    if (!Array.isArray(colorValue) || colorValue.length !== 2) return noUpdate();
    const meta = figure.layout.meta;
    if (meta.transport_mode !== 'full_resolution_lossless_png') return noUpdate();
    const currentScale = figure.layout.yaxis && figure.layout.yaxis.type === 'log' ? 'log' : 'linear';
    if (currentScale !== yAxisScale) return noUpdate();
    if (meta.display_colormap && colormap && meta.display_colormap !== colormap) return noUpdate();

    cancelRasterPreviews();
    const contrast = resolveContrast(meta, colorValue[0], colorValue[1]);
    const displayedMin = numeric(meta.display_color_min);
    const displayedMax = numeric(meta.display_color_max);
    if (
      displayedMin !== null && displayedMax !== null
      && Math.abs(displayedMin - contrast[0]) <= 0.051
      && Math.abs(displayedMax - contrast[1]) <= 0.051
    ) {
      return noUpdate();
    }
    queueRasterPreview(meta, contrast[0], contrast[1]);
    return noUpdate();
  }

  function extractDisplayMeta(figure) {
    const source = figure && figure.layout && figure.layout.meta;
    if (!source) return noUpdate();
    const keys = [
      'positive_y_min_hz', 'data_y_min_hz', 'data_y_max_hz',
      'display_y_min_hz', 'display_y_max_hz',
      'data_color_min', 'data_color_max', 'auto_color_min', 'auto_color_max',
      'display_color_min', 'display_color_max',
      'transport_mode', 'display_colormap',
      'uses_page_color_range', 'modal_item_id',
      'page_display_y_min_hz', 'page_display_y_max_hz',
      'page_display_color_min', 'page_display_color_max',
      'local_display_update_sequence',
    ];
    const result = {};
    keys.forEach((key) => {
      if (source[key] !== undefined) result[key] = source[key];
    });
    result.display_y_axis_scale = (
      figure.layout.yaxis && figure.layout.yaxis.type === 'log' ? 'log' : 'linear'
    );
    return result;
  }

  window.hydrophoneModalDisplay = {
    loadMatrix,
    preloadContrast,
    cancelContrastPreload,
    renderViewport,
    cancelPending: function () {
      cancelRasterPreviews();
      renderState.sequence += 1;
    },
  };
  window.dash_clientside = Object.assign({}, window.dash_clientside, {
    modalDisplay: {
      startViewRefresh,
      updateCommitted,
      previewContrast,
      commitRasterPreview,
      extractDisplayMeta,
    },
  });
})();
