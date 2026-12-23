# Hydrophone Acoustic Review Suite

Dash app for labeling, verifying, and exploring hydrophone detections with spectrograms, audio playback, notes, and time-frequency bounding boxes.

<table>
  <tr>
    <td align="center" valign="top" width="50%">
      <strong>Main app page</strong><br>
      <img src="app/assets/preview_main_page.png" alt="Main app page with real MAT spectrograms" width="100%">
    </td>
    <td align="center" valign="top" width="50%">
      <strong>Spectrogram review modal</strong><br>
      <img src="app/assets/preview_detail_modal.png" alt="Spectrogram review modal with audio controls" width="100%">
    </td>
  </tr>
</table>

## Install

```bash
git clone https://github.com/Spiffical/hydrophone-labeling-verification-app.git
cd hydrophone-labeling-verification-app

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -e .
```

The base install includes support for existing spectrogram files and on-the-fly generation from audio.

## Start

Use `python3 run.py` from the repository.

```bash
# Start in browse mode and choose folders in the app
python3 run.py

# Start from a folder of audio files and generate spectrograms
python3 run.py --mode label --data-dir /path/to/audio \
  --spectrogram-source audio_generated \
  --fft-window-sec 1.0 --fft-overlap 0.9 \
  --freq-min-hz 5 --freq-max-hz 100

# Verification with predictions
python3 run.py --mode verify --data-dir /path/to/data-root \
  --predictions-json /path/to/predictions.json
```

Useful startup flags:

| Flag | Purpose |
| --- | --- |
| `--data-dir` | Root folder to load at startup. Can be flat, device-only, or `DATE/DEVICE`. |
| `--audio-folder` | Audio folder override when audio is separate from `--data-dir`. |
| `--label-folder` | Existing MAT/NPY/image spectrogram folder. |
| `--spectrogram-source` | `existing` or `audio_generated`. |
| `--fft-window-sec` | FFT window duration in seconds for generated spectrograms. |
| `--fft-overlap` | FFT overlap ratio, `0` to `0.99`. |
| `--freq-min-hz`, `--freq-max-hz` | Frequency limits for generated spectrograms. |
| `--port`, `--host` | Server binding. |

The same spectrogram settings are also available from the gear icon in the app and in `config/default.yaml`.

If a running server seems stuck, `kill -USR1 <server pid>` prints every thread's stack to its stderr (the server log) and the server keeps running.

## Data

Supported spectrogram files: `.mat`, `.npy`, `.png`, `.jpg`, `.jpeg`.

Supported audio files: `.wav`, `.flac`, `.mp3`, `.ogg`.

Supported layouts:

```text
flat-folder/
  clip_001.wav
  clip_002.wav
  labels.json

data-root/
  2026-01-07/
    ICLISTENHF0001/
      spectrograms/ or mat_files/
      audio/
      predictions.json or labels.json
```

If no data path is supplied, click **Browse**, choose the root folder, review detected spectrogram/audio/prediction paths, then click **Load Data**.

## Labeling And Verification

Set your name and email from the top-right profile button before editing.

The dashboard automatically remembers date and device selections for each mode, plus review status, selected classes, and confidence thresholds, separately for each reviewer email. Reloading, reopening the dashboard, or switching back to a profile restores those settings. Preferences are saved in the current browser; they do not sync between browsers or computers, and clearing site data removes them. If a saved date or device is no longer available, the dashboard uses an available default.

Open a spectrogram card to review the detail modal. Use label rows to accept, reject, add, delete, or edit labels depending on the active mode. Save/confirm changes before leaving a reviewed item.

In **Edit labels**, click the star beside labels you use frequently. They appear in **Starred labels** at the top of every label editor: click a shortcut to select or remove it, then **Save Labels**. Starring a label only creates a shortcut; it does not label the clip. Favorites persist in this browser, separately for each reviewer email, and are not synced across devices.

In the spectrogram modal, use **← / →** for the previous/next clip and **E** to open **Edit labels**. Shortcuts pause while typing, adjusting sliders, or using another dialog; navigation still prompts about unsaved changes.

## Bounding Boxes

Bounding boxes store `time_start_sec`, `time_end_sec`, `freq_min_hz`, and `freq_max_hz` with the selected label.

In the spectrogram modal:

- Click the **+** button beside a label to start drawing a box for that label.
- Drag on the spectrogram to create the time-frequency box.
- Drag a box's edge or corner (or just outside it) to resize it, at any zoom; drag its middle to move it. **Esc** cancels a resize.
- Click **+** again to add another box for the same label.
- Use the box list to assign a tag or open the box editor.
- Use the editor to adjust label, tag, time limits, or frequency limits.
- Delete boxes with the red `x` shown on the box.

## Audio Controls

Cards include play/pause and seek controls when matching audio is found. The detail modal adds playback speed, amplification, an EQ, and **Only play visible frequencies**, which filters playback to the frequencies the main spectrogram shows (its visible range, or the part you zoomed into).

Use `--audio-transport mp3_cached` only if browser seeking is unreliable with original audio files.

For high-rate recordings (such as 256 kHz hydrophone files) over a slow link, set `transport: flac_resampled` in the `audio` section. Players then get a lossless 24-bit FLAC resampled to `flac_sample_rate` (default 16000), cached in `cache_dir`, with the next clips prepared in advance. Everything below 7/8 of half that rate (7 kHz at 16000) plays unchanged, and the file is about 12 times smaller than a 256 kHz original. Use it only for low-frequency calls such as fin whales and knocks: clicks and whistles need the original. Spectrograms are always made from the original files.

## Loading Speed

The dashboard fetches what a reviewer is likely to open next, always after what is on screen: the next clips' spectrograms and the start of their audio, then the rest of the recordings. The server draws those pictures while nobody is waiting for one. Pictures are lossless and recordings are sent as they are (unless `audio.transport` says otherwise), so none of this changes what reviewers see or hear.

The `cache` section of the config sets the limits:

| Setting | Default | Meaning |
|---|---|---|
| `max_memory_mb` | 2048 | Memory for spectrograms and pictures. Lower it on a machine shared with other servers. |
| `render_cache_mb` | 1024 | Disk space for pictures, kept between restarts; `0` turns it off. Nothing is written when the disk has under 2 GB free. |
| `render_cache_dir` | `~/.cache/hydrophone-labeling-verification/renders` | Where they are kept. Dashboards can share it. A changed recording, setting or app version makes new pictures; the longest-unused go first. |
| `prefetch_enabled` | `true` | Draw this page's and the next page's cards ahead of time. |
| `prefetch_pages` | 1 | How many pages ahead. |

## Prediction Format

Predictions and saved labels use the unified JSON format. See:

- [`docs/predictions_json_format.md`](docs/predictions_json_format.md)
- [`docs/integration_guide.md`](docs/integration_guide.md)
- [`shared/unified_prediction_tracker.py`](shared/unified_prediction_tracker.py)

## Test

```bash
pytest
node --test tests/*.test.cjs
```

For a silent native Web Audio regression check, serve the repository root locally (`python -m http.server 18060 --bind 127.0.0.1`) and open `http://127.0.0.1:18060/tests/audio_signal_regression.html`. The result should report `"passed": true`; it tests missing plot axes, rapid frequency changes, and disabling the filter without sending audio to speakers.
