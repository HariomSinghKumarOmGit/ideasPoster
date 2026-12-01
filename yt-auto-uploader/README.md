# YouTube Auto-Uploader (Local macOS Automation)

Automatically upload a set **quantity** of videos from a local folder to YouTube at a **particular time** every day directly from your Mac.

---

## 1. Install Dependencies

Open Terminal in this folder and run:

```bash
cd "/Users/hariomsingh/Desktop/costome thumbnial/yt-auto-uploader"
pip3 install -r requirements.txt
```

---

## 2. One-Time Google / YouTube API Setup

YouTube requires an official OAuth credential file (`client_secrets.json`) to upload videos on your behalf:

1. Go to [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project (e.g. `YT Auto Uploader`).
3. Go to **APIs & Services → Library**, search for **YouTube Data API v3**, and click **Enable**.
4. Go to **APIs & Services → OAuth consent screen**:
   - Choose **External**, fill in App name & your email, and save.
   - Under **Test users**, add the Google/YouTube account email you upload with.
5. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Application type: **Desktop app**.
   - Download the JSON file, rename it to `client_secrets.json`, and place it inside:
     `/Users/hariomsingh/Desktop/costome thumbnial/yt-auto-uploader/client_secrets.json`

Then sign in once from Terminal:

```bash
python3 uploader.py --auth
```

A browser window will open—log in to your YouTube channel and allow access. This saves `token.json` locally so future scheduled runs don't need you to log in again.

---

## 3. Configure Folder, Time & Quantity (`config.json`)

Edit `config.json`:

| Setting | Meaning | Example |
|---|---|---|
| `video_folder` | Folder where you drop your videos | `"/Users/hariomsingh/Desktop/costome thumbnial/yt-auto-uploader/videos_to_upload"` |
| `quantity_per_run` | How many videos to upload per scheduled run | `2` |
| `schedule_time` | Daily upload time in 24-hour `HH:MM` format | `"18:00"` (6:00 PM) |
| `privacy_status` | `"public"`, `"unlisted"`, or `"private"` | `"private"` (safe for testing) |
| `sort_order` | `"oldest_first"`, `"newest_first"`, or `"alphabetical"` | `"oldest_first"` |
| `move_after_upload` | Move uploaded videos to `uploaded_videos/` so they aren't re-uploaded | `true` |

### Optional Per-Video Title, Description & Thumbnail
If you put a video named `budget_clip.mp4` in `video_folder`, you can optionally place next to it:
- `budget_clip.png` (or `.jpg`) → automatically uploaded as its custom thumbnail.
- `budget_clip.json` → overrides title, description, tags, or privacy for that specific video:
  ```json
  {
    "title": "Budget Fallout: What Nobody Told You",
    "description": "Full breakdown from today's desk.",
    "tags": ["Finance", "Politics", "TheUnfilteredDesk"],
    "privacy_status": "public"
  }
  ```

---

## 4. Test & Turn On Daily Automation

1. **Check status:**
   ```bash
   python3 uploader.py --status
   ```
2. **Dry run (preview without uploading):**
   ```bash
   python3 uploader.py --dry-run
   ```
3. **Upload right now (manual trigger):**
   ```bash
   python3 uploader.py --run-now
   ```
4. **Enable daily automatic uploads at `schedule_time`:**
   ```bash
   python3 uploader.py --install-schedule
   ```
   *(If you change `schedule_time` in `config.json` later, re-run `--install-schedule`.)*
5. **Disable daily automatic uploads:**
   ```bash
   python3 uploader.py --uninstall-schedule
   ```

---

## Important Notes
- **Laptop must be awake** at `schedule_time` (or if asleep, macOS `launchd` runs the missed job shortly after the Mac wakes up).
- **YouTube API Quota:** Default YouTube Data API v3 quota is **10,000 units/day**, and each video upload uses **1,600 units** (~6 videos/day max on default quota).
- **Unverified OAuth App Note:** If your Google Cloud OAuth app is in "Testing" mode (unverified), YouTube may restrict videos uploaded by it to **private** until you either verify the app or switch them to public in YouTube Studio.
