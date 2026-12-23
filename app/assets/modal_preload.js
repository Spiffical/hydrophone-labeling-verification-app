/* Fetches what the reviewer is likely to open next, without slowing what is on screen.
 *
 * Over the VPN the link carries about 1 MB/s, so the order of downloads decides how
 * long a reviewer waits. The clip on screen comes first: its spectrogram, then the
 * start of its audio. After that, one step at a time: the next clip's spectrogram and
 * the start of its audio, the clips after it, the data behind the contrast control and
 * last the whole recordings. Opening another clip, playing or seeking stops the
 * downloads that are not needed for it. */
(function () {
  'use strict';

  const AUDIO_HEAD_BYTES = 1024 * 1024;
  // Chrome reads a recording's last block to learn how long it is.
  const AUDIO_TAIL_BYTES = 64 * 1024;
  const AUDIO_CHUNK_BYTES = 2 * 1024 * 1024;
  const CURRENT_AUDIO_WAIT_MS = 8000;
  const HOLD_LIMIT_MS = 10000;
  const HOVER_MS = 120;
  const MAX_IMAGES_PER_CLIP = 8;
  const MAX_KEPT_IMAGES = 64;

  const images = new Map(); // url -> { element, promise, done }
  const sources = new Map(); // sources url -> promise of its image urls
  const audio = new Map(); // url -> { size, parts: Set of fetched part starts }
  const holds = new Map(); // reason -> timer
  const prepared = new Set();
  let plan = { id: 0, itemId: null, signature: null, clips: [], audioUrls: [] };
  let hoverPlan = 0;
  let transfer = null; // the interruptible download under way
  let wake = [];

  // Other browsers do not keep parts of a file, only whole ones.
  function keepsPartialFiles() {
    return /\b(Chrome|Chromium)\//.test((window.navigator || {}).userAgent || '');
  }

  function delay(ms) {
    return new Promise(function (resolve) { window.setTimeout(resolve, ms); });
  }

  function superseded() {
    const error = new Error('Preload superseded.');
    error.superseded = true;
    return error;
  }

  // --- holding back -------------------------------------------------------

  function interruptTransfer() {
    if (transfer) {
      transfer.abort();
      transfer = null;
    }
  }

  // Something the reviewer waits for is loading: leave it the link.
  function hold(reason) {
    window.clearTimeout(holds.get(reason));
    holds.set(reason, window.setTimeout(function () { release(reason); }, HOLD_LIMIT_MS));
    interruptTransfer();
  }

  function release(reason) {
    if (!holds.has(reason)) return;
    window.clearTimeout(holds.get(reason));
    holds.delete(reason);
    if (!holds.size) {
      const waiting = wake;
      wake = [];
      waiting.forEach(function (resolve) { resolve(); });
    }
  }

  function clear() {
    return holds.size ? new Promise(function (resolve) { wake.push(resolve); }) : Promise.resolve();
  }

  // --- images -------------------------------------------------------------

  function currentViewport() {
    const lifecycle = window.hydrophoneModalLifecycle;
    return (lifecycle && lifecycle.viewport) || null;
  }

  // Image addresses carry the size of the plot. The server may have built these
  // before it knew the modal's size, so ask for the size the clip will open with.
  function atCurrentSize(url, maximumWidth) {
    const viewport = currentViewport();
    if (!viewport || !viewport.pixel_width || !viewport.pixel_height) return url;
    const width = Math.min(viewport.pixel_width, maximumWidth || viewport.pixel_width);
    const sized = url.replace(/&mw=\d+/, `&mw=${width}`);
    return maximumWidth ? sized : sized.replace(/&mh=\d+/, `&mh=${viewport.pixel_height}`);
  }

  // The part of an image's address that names its clip.
  function clipToken(url) {
    return String(url || '').split('?')[0].split('/').pop();
  }

  function loadImage(url, urgent, clip) {
    const known = images.get(url);
    if (known) {
      images.delete(url);
      images.set(url, known);
      if (urgent) known.element.fetchPriority = 'high';
      return known.promise;
    }
    const element = new window.Image();
    const entry = { element, clip, done: false };
    entry.promise = new Promise(function (resolve) {
      element.onload = function () {
        entry.done = true;
        // Decoded now, so it appears the moment the clip opens.
        if (typeof element.decode === 'function') element.decode().catch(function () {}).then(resolve);
        else resolve();
      };
      element.onerror = function () {
        images.delete(url);
        resolve();
      };
    });
    element.decoding = 'async';
    element.fetchPriority = urgent ? 'high' : 'low';
    element.src = url;
    images.set(url, entry);
    while (images.size > MAX_KEPT_IMAGES) images.delete(images.keys().next().value);
    return entry.promise;
  }

  function cancelImagesExcept(clips) {
    Array.from(images.entries()).forEach(function ([url, entry]) {
      if (!entry.done && !clips.has(entry.clip)) {
        images.delete(url);
        entry.element.onload = null;
        entry.element.onerror = null;
        entry.element.src = '';
      }
    });
  }

  function imageUrls(sourcesUrl) {
    if (!sourcesUrl) return Promise.resolve([]);
    if (!sources.has(sourcesUrl)) {
      sources.set(sourcesUrl, window.fetch(sourcesUrl, { credentials: 'same-origin' })
        .then(function (response) {
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          return response.json();
        })
        .then(function (body) {
          return Array.isArray(body.images) ? body.images.slice(0, MAX_IMAGES_PER_CLIP) : [];
        })
        .catch(function () {
          sources.delete(sourcesUrl);
          return [];
        }));
      while (sources.size > 200) sources.delete(sources.keys().next().value);
    }
    return sources.get(sourcesUrl);
  }

  function clipImageUrls(clip) {
    return imageUrls(atCurrentSize(clip.sources_url || '')).then(function (urls) {
      return urls.concat((clip.images || []).map(function (url) { return atCurrentSize(url, 1400); }));
    });
  }

  function loadClipImages(clip, urgent) {
    const token = clipToken(clip.sources_url);
    return clipImageUrls(clip).then(function (urls) {
      return Promise.all(urls.map(function (url) { return loadImage(url, urgent, token); }));
    });
  }

  // --- audio --------------------------------------------------------------

  function fetchPart(url, start, end) {
    const controller = new window.AbortController();
    transfer = controller;
    const range = start === null ? {} : { Range: `bytes=${start}-${end}` };
    return window.fetch(url, {
      credentials: 'same-origin', priority: 'low', signal: controller.signal, headers: range,
    }).then(function (response) {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const total = /\/(\d+)$/.exec(response.headers.get('Content-Range') || '');
      return response.arrayBuffer().then(function (body) {
        return { size: total ? Number(total[1]) : body.byteLength, whole: response.status === 200 };
      });
    }).finally(function () {
      if (transfer === controller) transfer = null;
    });
  }

  function audioState(url) {
    if (!audio.has(url)) audio.set(url, { size: null, whole: false, parts: new Set() });
    while (audio.size > 64) audio.delete(audio.keys().next().value);
    return audio.get(url);
  }

  function loadAudioPart(url, start, end) {
    const state = audioState(url);
    if (state.whole || state.parts.has(start)) return Promise.resolve(state);
    return fetchPart(url, start, end).then(function (result) {
      state.size = result.size;
      state.whole = state.whole || result.whole;
      state.parts.add(start);
      return state;
    });
  }

  // Enough to start playing at once.
  function loadAudioStart(url) {
    if (!keepsPartialFiles()) return Promise.resolve();
    return loadAudioPart(url, 0, AUDIO_HEAD_BYTES - 1).then(function (state) {
      if (state.whole || state.size <= AUDIO_HEAD_BYTES) return state;
      return loadAudioPart(url, Math.max(AUDIO_HEAD_BYTES, state.size - AUDIO_TAIL_BYTES), state.size - 1);
    });
  }

  // The next part of the recording still missing, or null when it is all here.
  function nextAudioPart(url) {
    const state = audioState(url);
    if (state.whole) return null;
    if (!keepsPartialFiles()) return [null, null];
    if (state.size === null) return [0, AUDIO_HEAD_BYTES - 1];
    for (let start = AUDIO_HEAD_BYTES; start < state.size; start += AUDIO_CHUNK_BYTES) {
      if (!state.parts.has(start)) return [start, Math.min(start + AUDIO_CHUNK_BYTES, state.size) - 1];
    }
    return null;
  }

  // --- the plan for the clip on screen ------------------------------------

  function modalAudio() {
    return document.getElementById('modal-player-audio');
  }

  function currentAudioReady() {
    const player = modalAudio();
    if (!player || !(player.getAttribute('data-audio-src') || player.getAttribute('src'))) return true;
    return Boolean(player.getAttribute('src')) && player.readyState >= 3;
  }

  function whenCurrentClipLoaded(meta, current) {
    const lifecycle = window.hydrophoneModalLifecycle;
    const shown = lifecycle && typeof lifecycle.whenShown === 'function'
      ? lifecycle.whenShown(meta.modal_item_id) : Promise.resolve();
    const deadline = Date.now() + CURRENT_AUDIO_WAIT_MS;
    function waitForAudio() {
      if (!current() || currentAudioReady() || Date.now() > deadline) return Promise.resolve();
      return delay(100).then(waitForAudio);
    }
    return shown.then(waitForAudio);
  }

  function run(steps, current) {
    function attempt(step) {
      return clear().then(function () {
        if (!current()) throw superseded();
        return step();
      }).catch(function (error) {
        if (error && error.superseded) throw error;
        // Cut short by hold(): again once the link is free. Failed: go on, as
        // nothing on screen depends on it.
        return error && error.name === 'AbortError' ? attempt(step) : null;
      });
    }
    return steps.reduce(function (previous, step) {
      return previous.then(function () { return attempt(step); });
    }, Promise.resolve()).catch(function (error) {
      if (!error || !error.superseded) throw error;
    });
  }

  // A whole recording, part by part; a part cut short by hold() is asked for again.
  function loadWholeAudio(url, current, failures) {
    const part = nextAudioPart(url);
    if (!part || !current()) return Promise.resolve();
    return clear().then(function () {
      if (!current()) return null;
      return loadAudioPart(url, part[0], part[1]).then(
        function () { return loadWholeAudio(url, current, 0); },
        function (error) {
          if (error && error.name === 'AbortError') return loadWholeAudio(url, current, failures || 0);
          return (failures || 0) < 1 ? loadWholeAudio(url, current, 1) : null;
        }
      );
    });
  }

  function setClip(meta) {
    const itemId = String((meta && meta.modal_item_id) || '');
    const clips = meta && Array.isArray(meta.preload_clips) ? meta.preload_clips : [];
    // A redraw of the same clip (another colour map, say) does not name them again.
    const audioUrls = meta && Array.isArray(meta.prefetch_audio_urls) ? meta.prefetch_audio_urls
      : (itemId && itemId === plan.itemId ? plan.audioUrls : []);
    release('navigation');
    // Drawing a box changes the figure, not the clip.
    const signature = JSON.stringify([itemId, clips.map(function (clip) { return clip.sources_url; }), audioUrls]);
    if (signature === plan.signature) return plan.finished;
    const id = plan.id + 1;
    plan = { id, itemId, signature, clips, audioUrls, finished: Promise.resolve() };
    hoverPlan += 1;
    interruptTransfer();
    if (!itemId) return plan.finished;
    const current = function () { return plan.id === id; };
    const at = function (distance) {
      return clips.find(function (clip) { return clip.distance === distance; });
    };
    const imageStep = function (clip) {
      return clip ? [function () { return loadClipImages(clip, false); }] : [];
    };
    const startStep = function (url) {
      return url ? [function () { return loadAudioStart(url); }] : [];
    };
    const display = window.hydrophoneModalDisplay;
    if (display && display.cancelContrastPreload) display.cancelContrastPreload();
    cancelImagesExcept(new Set([meta.modal_image_url].concat(
      [at(1), at(2), at(-1)].filter(Boolean).map(function (clip) { return clip.sources_url; })
    ).map(clipToken)));
    const later = clips.filter(function (clip) { return clip.distance > 2; });
    const steps = [].concat(
      [function () { return whenCurrentClipLoaded(meta, current); }],
      imageStep(at(1)), startStep(audioUrls[0]),
      imageStep(at(2)), startStep(audioUrls[1]),
      imageStep(at(-1)),
      // So the first change of contrast needs no download.
      [function () {
        return display && typeof display.preloadContrast === 'function'
          ? display.preloadContrast(meta, current) : null;
      }],
      ...later.map(imageStep),
      [function () {
        const player = modalAudio();
        const url = player && (player.getAttribute('data-audio-src') || player.getAttribute('src'));
        return url ? loadWholeAudio(url, current) : null;
      }],
      audioUrls.map(function (url) { return function () { return loadWholeAudio(url, current); }; })
    );
    plan.finished = run(steps, current);
    return plan.finished;
  }

  // --- a click on Next, Previous or a card --------------------------------

  // Its images start with the click instead of after the server has answered it.
  function openSoon(distance) {
    const clip = plan.clips.find(function (candidate) { return candidate.distance === distance; });
    // Stops the present clip's remaining steps.
    plan.id += 1;
    plan.signature = null;
    hold('navigation');
    const display = window.hydrophoneModalDisplay;
    if (display && display.cancelContrastPreload) display.cancelContrastPreload();
    if (clip) loadClipImages(clip, true);
  }

  function pictureSources(image) {
    const template = image && image.getAttribute('data-modal-sources');
    const viewport = currentViewport();
    return template && viewport && viewport.pixel_width && viewport.pixel_height
      ? atCurrentSize(template) : null;
  }

  // Any of a card's spectrograms opens the same view.
  function cardSources(target) {
    const picture = target && target.closest ? target.closest('img[data-lazy-spectrogram="true"]') : null;
    const card = picture && picture.closest('.spectrogram-card');
    return card ? pictureSources(card.querySelector('img[data-modal-sources]')) : null;
  }

  function onPointerOver(event) {
    const url = cardSources(event.target);
    if (!url) return;
    hoverPlan += 1;
    const mine = hoverPlan;
    window.setTimeout(function () {
      if (mine === hoverPlan) loadClipImages({ sources_url: url }, false);
    }, HOVER_MS);
  }

  function onPointerOut(event) {
    if (cardSources(event.target)) hoverPlan += 1;
  }

  function onPointerDown(event) {
    const url = cardSources(event.target);
    if (!url || event.button) return;
    hoverPlan += 1;
    cancelImagesExcept(new Set([clipToken(url)]));
    loadClipImages({ sources_url: url }, true);
  }

  function onClick(event) {
    const button = event.target && event.target.closest
      ? event.target.closest('#modal-nav-next, #modal-nav-prev') : null;
    if (!button || button.disabled || button.getAttribute('aria-disabled') === 'true') return;
    openSoon(button.id === 'modal-nav-next' ? 1 : -1);
  }

  function onScreen(img) {
    const box = img.getBoundingClientRect();
    return box.bottom > 0 && box.top < window.innerHeight;
  }

  // The clips on the page are drawn on the server while it has nothing else to do,
  // so any of them opens without that wait.
  function prepareVisibleCards() {
    const viewport = currentViewport();
    if (!viewport || document.hidden) return;
    const pictures = Array.from(document.querySelectorAll('img[data-modal-sources]'));
    if (!pictures.length || !pictures.some(function (img) { return img.getClientRects().length > 0; })) return;
    const modal = document.getElementById('image-modal');
    const modalOpen = Boolean(modal) && modal.getClientRects().length > 0;
    // The cards themselves come first.
    if (pictures.some(function (img) {
      const box = img.closest('.spectrogram-image-container');
      return box && box.classList.contains('spec-loading') && onScreen(img);
    })) {
      if (!modalOpen) cancelImagesExcept(new Set());
      return;
    }
    // Reviewing mostly starts with the first card on screen.
    const first = modalOpen ? null : pictures.find(onScreen);
    if (first) loadClipImages({ sources_url: pictureSources(first) }, false);
    const urls = pictures.map(pictureSources)
      .filter(function (url) { return url && !prepared.has(url); }).slice(0, 48);
    if (!urls.length) return;
    urls.forEach(function (url) { prepared.add(url); });
    while (prepared.size > 1000) prepared.delete(prepared.values().next().value);
    window.fetch('/modal-image-prepare', {
      method: 'POST',
      credentials: 'same-origin',
      priority: 'low',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ urls: urls }),
    }).catch(function () {
      urls.forEach(function (url) { prepared.delete(url); });
    });
  }

  if (typeof document !== 'undefined' && document.addEventListener) {
    document.addEventListener('pointerover', onPointerOver, true);
    document.addEventListener('pointerout', onPointerOut, true);
    document.addEventListener('pointerdown', onPointerDown, true);
    document.addEventListener('click', onClick, true);
    // Media events do not bubble, but they can be caught on the way down.
    ['waiting', 'seeking'].forEach(function (name) {
      document.addEventListener(name, function (event) {
        if (event.target === modalAudio()) hold('playback');
      }, true);
    });
    ['canplay', 'playing', 'seeked', 'error', 'emptied'].forEach(function (name) {
      document.addEventListener(name, function (event) {
        if (event.target === modalAudio()) release('playback');
      }, true);
    });
    window.setInterval(prepareVisibleCards, 1500);
  }

  window.hydrophonePreload = {
    setClip,
    hold,
    release,
    // For tests.
    atCurrentSize,
    nextAudioPart,
  };
}());
