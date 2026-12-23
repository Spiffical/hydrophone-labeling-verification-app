const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const asset = (name) => fs.readFileSync(path.join(__dirname, '../app/assets', name), 'utf8');
const settle = () => new Promise((resolve) => setImmediate(() => setImmediate(resolve)));
const CHROME = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36';

// A page whose downloads finish only when the test says so.
function page({ userAgent = CHROME, player = null } = {}) {
  const log = [];
  const requests = [];
  const pictures = [];
  const listeners = {};
  class Picture {
    set src(url) {
      if (!url) { this.cancelled = true; log.push(`drop ${this.url}`); return; }
      this.url = url;
      pictures.push(this);
      log.push(`image ${url}`);
    }
  }
  const document = {
    hidden: false,
    getElementById: (id) => (id === 'modal-player-audio' ? player : null),
    querySelectorAll: () => [],
    addEventListener: (name, handler) => { (listeners[name] = listeners[name] || []).push(handler); },
  };
  const window = {
    document,
    navigator: { userAgent },
    Image: Picture,
    AbortController,
    setTimeout, clearTimeout,
    setInterval: () => 0,
    hydrophoneModalLifecycle: { viewport: { pixel_width: 1920, pixel_height: 1200 }, whenShown: () => Promise.resolve() },
    fetch: (url, options = {}) => new Promise((resolve, reject) => {
      const range = (options.headers || {}).Range || '';
      log.push(`fetch ${url} ${range}`.trim());
      const request = { url, range, resolve, reject };
      requests.push(request);
      if (options.signal) {
        options.signal.addEventListener('abort', () => {
          log.push(`abort ${url} ${range}`.trim());
          reject(Object.assign(new Error('aborted'), { name: 'AbortError' }));
        });
      }
    }),
  };
  vm.runInNewContext(asset('modal_preload.js'), { window, document, Promise, Map, Set, Error, Date, JSON, Array, Math, Number, String, Boolean, Object });
  const take = (match) => {
    const index = requests.findIndex((request) => request.url.includes(match));
    assert.notEqual(index, -1, `no request for ${match} in ${log.join(' | ')}`);
    return requests.splice(index, 1)[0];
  };
  return {
    window, log, pictures, listeners,
    async list(match, images) {
      take(match).resolve({ ok: true, json: () => Promise.resolve({ images }) });
      await settle();
    },
    async audio(match, size, status = 206) {
      take(match).resolve({
        ok: true, status, headers: { get: () => `bytes 0-1/${size}` },
        arrayBuffer: () => Promise.resolve(new ArrayBuffer(8)),
      });
      await settle();
    },
    async loadPictures() {
      pictures.splice(0).forEach((picture) => picture.onload && picture.onload());
      await settle();
    },
  };
}

const clip = (distance, name) => ({
  distance, sources_url: `/modal-image-sources/${name}?a=1&mw=1&mh=1&tile_s=300&tm=float32`, images: [],
});
const meta = (extra) => ({
  modal_item_id: 'current', modal_image_url: '/modal-image/current?a=1',
  preload_clips: [clip(1, 'one'), clip(2, 'two')], prefetch_audio_urls: ['/audio-file/one', '/audio-file/two'], ...extra,
});

test('the next clip comes first, then the start of its audio, then the clip after', async () => {
  const p = page();
  p.window.hydrophonePreload.setClip(meta());
  await settle();
  // Asked for at the size the modal really has.
  assert.deepEqual(p.log, ['fetch /modal-image-sources/one?a=1&mw=1920&mh=1200&tile_s=300&tm=float32']);

  await p.list('sources/one', ['/modal-image/one?tile_c0=0', '/modal-image/one?tile_c0=9']);
  assert.deepEqual(p.log.slice(1), ['image /modal-image/one?tile_c0=0', 'image /modal-image/one?tile_c0=9']);

  await p.loadPictures();
  assert.equal(p.log[3], 'fetch /audio-file/one bytes=0-1048575');
  await p.audio('/audio-file/one', 20000000);
  assert.equal(p.log[4], 'fetch /audio-file/one bytes=19934464-19999999');
  await p.audio('/audio-file/one', 20000000);
  assert.match(p.log[5], /^fetch \/modal-image-sources\/two/);
});

test('playback that runs dry gets the link, and the cut download is asked for again', async () => {
  const player = { getAttribute: () => null };
  const p = page({ player });
  p.window.hydrophonePreload.setClip(meta());
  await settle();
  await p.list('sources/one', []);
  assert.equal(p.log.at(-1), 'fetch /audio-file/one bytes=0-1048575');

  p.listeners.waiting.forEach((handler) => handler({ target: player }));
  await settle();
  assert.equal(p.log.at(-1), 'abort /audio-file/one bytes=0-1048575');

  p.listeners.playing.forEach((handler) => handler({ target: player }));
  await settle();
  assert.equal(p.log.at(-1), 'fetch /audio-file/one bytes=0-1048575');
});

test('Next starts that clip at once and drops the rest', async () => {
  const p = page();
  p.window.hydrophonePreload.setClip(meta());
  await settle();
  await p.list('sources/one', []);
  const button = { id: 'modal-nav-next', disabled: false, getAttribute: () => null };
  p.listeners.click.forEach((handler) => handler({ target: { closest: () => button } }));
  await settle();
  assert.equal(p.log.at(-1), 'abort /audio-file/one bytes=0-1048575');

  // The clip opens: its own neighbours are next, and nothing of the old plan.
  p.window.hydrophonePreload.setClip(meta({
    modal_item_id: 'one', modal_image_url: '/modal-image/one?a=1', preload_clips: [clip(1, 'three')], prefetch_audio_urls: [],
  }));
  await settle();
  assert.match(p.log.at(-1), /^fetch \/modal-image-sources\/three/);
});

test('pictures of clips no longer near are cancelled, those still wanted are kept', async () => {
  const p = page();
  p.window.hydrophonePreload.setClip(meta());
  await settle();
  await p.list('sources/one', ['/modal-image/one?tile_c0=0']);
  p.window.hydrophonePreload.setClip(meta({ modal_item_id: 'one', modal_image_url: '/modal-image/one?a=1', preload_clips: [] }));
  assert.equal(p.log.some((line) => line.startsWith('drop')), false);
  p.window.hydrophonePreload.setClip(meta({ modal_item_id: 'far', modal_image_url: '/modal-image/far?a=1', preload_clips: [] }));
  assert.equal(p.log.at(-1), 'drop /modal-image/one?tile_c0=0');
});

test('drawing a box does not start the plan again', async () => {
  const p = page();
  p.window.hydrophonePreload.setClip(meta());
  await settle();
  const before = p.log.length;
  p.window.hydrophonePreload.setClip(meta());
  await settle();
  assert.equal(p.log.length, before);
});

test('a failed download does not stop the ones after it', async () => {
  const p = page();
  p.window.hydrophonePreload.setClip(meta({ prefetch_audio_urls: [] }));
  await settle();
  await p.list('sources/one', ['/modal-image/one?tile_c0=0']);
  p.pictures.splice(0).forEach((picture) => picture.onerror());
  await settle();
  assert.match(p.log.at(-1), /^fetch \/modal-image-sources\/two/);
});

test('recordings are cut into parts only where the browser can put them together', async () => {
  const preload = page().window.hydrophonePreload;
  assert.deepEqual(Array.from(preload.nextAudioPart('/audio-file/x')), [0, 1048575]);
  const firefox = page({ userAgent: 'Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0' });
  assert.deepEqual(Array.from(firefox.window.hydrophonePreload.nextAudioPart('/audio-file/x')), [null, null]);
  firefox.window.hydrophonePreload.setClip(meta({ preload_clips: [] }));
  await settle();
  // Whole, and only after everything else.
  assert.equal(firefox.log.at(-1), 'fetch /audio-file/one');
});

// --- the contrast control -------------------------------------------------

function displayPage(meta, graphMeta) {
  const fetched = [];
  const graph = { layout: { meta: graphMeta || meta, images: [{ source: '/modal-image/a' }] } };
  const noUpdate = { noUpdate: true };
  const window = {
    dash_clientside: { no_update: noUpdate, callback_context: { triggered: [{ prop_id: 'modal-colorbar-slider.drag_value' }] } },
    setTimeout, clearTimeout, location: { href: 'http://x/' },
  };
  const document = { querySelector: () => graph, getElementById: () => null };
  vm.runInNewContext(asset('modal_display_clientside.js'), {
    window, document, console: { warn() {} }, URL, AbortController, Uint8Array, Float32Array, Promise, Map,
    fetch: (url, options) => { fetched.push({ url, options }); return Promise.resolve(window.answer || { ok: false, status: 500 }); },
  });
  return { window, fetched, noUpdate, figure: { data: [{}], layout: { meta, yaxis: { type: 'linear', range: [0, 1] }, images: [{ source: '/modal-image/a' }] } } };
}

const rasterMeta = {
  modal_item_id: 'a', transport_mode: 'full_resolution_lossless_png', modal_data_url: '/modal-data/a?x=1',
  auto_color_min: 30.918, auto_color_max: 54.754, display_color_min: 30.918, display_color_max: 54.754,
  data_y_min_hz: 0, data_y_max_hz: 1, page_display_y_min_hz: 0, page_display_y_max_hz: 1,
};

test('setting the slider to a clip\'s own levels fetches and redraws nothing', async () => {
  const p = displayPage(rasterMeta);
  assert.equal(p.window.dash_clientside.modalDisplay.previewContrast([30.92, 54.75], 'linear', p.figure), p.noUpdate);
  await settle();
  assert.equal(p.fetched.length, 0);
  // A real drag does.
  p.window.dash_clientside.modalDisplay.previewContrast([31.5, 54.75], 'linear', p.figure);
  await settle();
  assert.equal(p.fetched.length, 1);
  assert.match(p.fetched[0].url, /^\/modal-data\/a\?x=1.*&enc=shuffle$/);
});

test('dragging back to the clip\'s own levels redraws what an earlier drag changed', async () => {
  const p = displayPage(rasterMeta, { ...rasterMeta, display_color_min: 40, display_color_max: 50 });
  p.window.dash_clientside.modalDisplay.previewContrast([30.92, 54.75], 'linear', p.figure);
  await settle();
  assert.equal(p.fetched.length, 1);
});

test('levels sent with their bytes regrouped are put back exactly', async () => {
  const p = displayPage(rasterMeta);
  const values = Float32Array.from([1.5, -2.25, 3e-7, 1e9, -0, 42]);
  const bytes = new Uint8Array(values.buffer);
  const shuffled = new Uint8Array(bytes.length);
  bytes.forEach((byte, index) => { shuffled[(index % 4) * values.length + Math.floor(index / 4)] = byte; });
  const headers = { 'X-Spectrogram-Rows': '2', 'X-Spectrogram-Columns': '3', 'X-Spectrogram-Dtype': 'float32-le-shuffled' };
  p.window.answer = { ok: true, headers: { get: (name) => headers[name] }, arrayBuffer: () => Promise.resolve(shuffled.buffer) };
  const matrix = await p.window.hydrophoneModalDisplay.loadMatrix('/modal-data/b?x=1');
  assert.deepEqual(Array.from(matrix.values), Array.from(values));
  assert.equal(matrix.rows, 2);
});

// --- the size the first clip is drawn at ----------------------------------

test('the plot size is known before the modal has ever been open, and remembered after', () => {
  const store = new Map();
  const box = { width: 0, height: 0 };
  const window = {
    dash_clientside: { no_update: null }, innerWidth: 1920, innerHeight: 1080, devicePixelRatio: 1,
    localStorage: { getItem: (key) => store.get(key) || null, setItem: (key, value) => store.set(key, value) },
    addEventListener() {}, setTimeout, clearTimeout,
  };
  let open = false;
  const document = {
    getElementById: () => (open ? { getBoundingClientRect: () => box } : null),
    querySelector: () => null, addEventListener() {}, readyState: 'complete',
  };
  vm.runInNewContext(asset('modal_lifecycle_clientside.js'), { window, document, console, Map, Promise });
  const measure = () => window.dash_clientside.modalLifecycle.measureViewport(1, null);
  assert.deepEqual([measure().pixel_width, measure().pixel_height], [1216, 832]);
  open = true;
  Object.assign(box, { width: 1000, height: 700 });
  measure();
  assert.equal(store.size, 0); // may still be opening
  measure();
  open = false;
  assert.deepEqual([measure().pixel_width, measure().pixel_height], [1024, 704]);
  window.innerWidth = 1500; // another window size
  assert.equal(measure().pixel_width, 1024);
  assert.notEqual(measure().pixel_height, 704);
});
