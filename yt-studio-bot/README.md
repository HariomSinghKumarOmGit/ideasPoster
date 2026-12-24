# YouTube Studio Multi-Channel Bot (No Google Cloud / No Card)

Automates YouTube Studio directly in Chrome using **Playwright**:
- **3 separate Chrome profiles** (one per YouTube account/channel)
- **3 separate video folders** (`videos/channel_1`, `videos/channel_2`, `videos/channel_3`)
- **Batches of 15** up to `quantity_per_run` (default `70`)
- **Deletes each video locally** right after YouTube Studio confirms it is saved (`"after_upload": "delete"`)

---

## 0. Launch the Web UI (Easiest Way)

Start the local dashboard in Terminal:

```bash
cd "/Users/hariomsingh/Desktop/costome thumbnial/yt-studio-bot"
python3 ui_server.py
```

It opens `http://127.0.0.1:8765` in your browser, where you can:
- Switch between all 3 channel profiles (or add more)
- Edit folders, batch size (15), quantity per run, visibility, and delete/move behavior
- Sign into Chrome per channel
- Enable/disable the daily macOS schedule time for each channel
- View pending queue, recent uploads, and live logs

---

## 1. Sign Into Your 3 Channels (One-Time)

Run these one by one; a Chrome window will open for each channel—sign into that channel's Google/YouTube account, wait for YouTube Studio to load, then press **Enter** in Terminal:

```bash
cd "/Users/hariomsingh/Desktop/costome thumbnial/yt-studio-bot"

python3 studio_uploader.py --login --channel channel_1
python3 studio_uploader.py --login --channel channel_2
python3 studio_uploader.py --login --channel channel_3
```

---

## 2. Add Your Videos & Configure (`channels.json`)

Drop your videos into each channel's folder (or point `video_folder` in `channels.json` to your existing folders):
- `videos/channel_1/`
- `videos/channel_2/`
- `videos/channel_3/`

Key settings in `channels.json`:
- `batch_size`: `15` (processes in batches of 15)
- `quantity_per_run`: `70` (or set to e.g. `15` if you only want 15 per scheduled run)
- `schedule_time`: `"18:00"`, `"19:00"`, `"20:00"` (staggered 1 hour apart per channel)
- `visibility`: `"private"` (change to `"public"` when ready)
- `after_upload`: `"delete"` (deletes local video after confirmed upload; can also be `"move"` or `"keep"`)

---

## 3. Run & Schedule

- **Check status of all 3 channels:**
  ```bash
  python3 studio_uploader.py --status
  ```
- **Dry run (preview batches without uploading or deleting):**
  ```bash
  python3 studio_uploader.py --dry-run --all
  ```
- **Upload now (one channel or all 3):**
  ```bash
  python3 studio_uploader.py --run-now --channel channel_1
  python3 studio_uploader.py --run-now --all
  ```
- **Enable daily macOS schedule for all 3 channels:**
  ```bash
  python3 studio_uploader.py --install-schedule --all
  ```
- **Disable schedules:**
  ```bash
  python3 studio_uploader.py --uninstall-schedule --all
  ```

> **Note:** If an upload step fails due to a YouTube Studio UI update or popup, a screenshot is saved in `logs/error_<channel>_<timestamp>.png` so you can see exactly what appeared.

---

## 4. GitHub Actions Download & Auto-Unzip Route (`fb8b393` onward)

All **Run Pipeline / Auto Pilot / Headless Bot** launches in `pipeline_runner.py` (`launch_mycliper_ui()` and `headless_queue.py`) automatically use the `mycliper` GitHub Actions fast-internet route whenever `mycliper/.github_cloud_config.json` has `"use_cloud_backend": true`:
1. `ensure_github_cloud_route()` logs `[CloudRoute] Active -> HariomSinghKumarOmGit/BulkClipper` and auto-syncs `mycliper/cookies.txt` to GitHub secret `YT_COOKIES_TXT` if changed (SHA-256 cached).
2. `mycliper/yt_downloader.py` runs video, audio, and subtitle downloads on GitHub Actions (`cloud_download.yml`), fetches the ZIP artifact, and **auto-unzips** directly into `downloaded_videos/` before clipping and uploading continue normally.
3. No UI changes required. Toggle `"use_cloud_backend"` to `false` in `mycliper/.github_cloud_config.json` anytime to revert to local downloading.

- **Related `BulkClipper` (`mycliper`) commit range:** `c2caa3f` → `d98d670` → `dbbb9eb`
- **This repo (`ideasPoster`) baseline before cloud route hook:** `fb8b393`
