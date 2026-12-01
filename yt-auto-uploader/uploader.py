#!/usr/bin/env python3
"""
YouTube Auto-Uploader for macOS.

Uploads a configured quantity of videos from a local folder to YouTube
on a daily schedule (via macOS launchd) or on demand.
"""

import argparse
import http.client
import json
import logging
import os
import plistlib
import random
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
CLIENT_SECRETS_PATH = BASE_DIR / "client_secrets.json"
TOKEN_PATH = BASE_DIR / "token.json"
LOG_DIR = BASE_DIR / "logs"
UPLOADED_LOG_PATH = BASE_DIR / "uploaded_log.json"

LAUNCHD_LABEL = "com.ytautouploader.daily"
LAUNCHD_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]

RETRIABLE_STATUS_CODES = {500, 502, 503, 504}
THUMBNAIL_EXTENSIONS = (".png", ".jpg", ".jpeg")


def setup_logging() -> logging.Logger:
    """Configure file and console logging."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / "uploader.log"

    logger = logging.getLogger("yt_uploader")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
        logger.addHandler(stream_handler)
    return logger


def load_config() -> dict[str, Any]:
    """Load and validate config.json."""
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Config file not found: {CONFIG_PATH}")
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        config = json.load(f)

    required_keys = ["video_folder", "quantity_per_run", "schedule_time", "privacy_status"]
    for key in required_keys:
        if key not in config:
            raise ValueError(f"Missing required key '{key}' in {CONFIG_PATH}")
    return config


def load_uploaded_log() -> dict[str, Any]:
    """Load the history of uploaded files."""
    if not UPLOADED_LOG_PATH.exists():
        return {"uploads": []}
    with UPLOADED_LOG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_uploaded_log(data: dict[str, Any]) -> None:
    """Persist the history of uploaded files."""
    with UPLOADED_LOG_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def get_authenticated_service(logger: logging.Logger, allow_interactive: bool = False):
    """Build an authenticated YouTube Data API v3 service."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError(
            "Missing Google API packages. Run: pip3 install -r requirements.txt"
        ) from exc

    creds = None
    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            logger.info("Refreshing expired OAuth token...")
            creds.refresh(Request())
        elif allow_interactive:
            if not CLIENT_SECRETS_PATH.exists():
                raise FileNotFoundError(
                    f"Missing {CLIENT_SECRETS_PATH}. Download OAuth Desktop credentials from Google Cloud Console."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRETS_PATH), SCOPES)
            creds = flow.run_local_server(port=0)
        else:
            raise RuntimeError(
                "Not authenticated yet. Run 'python3 uploader.py --auth' once to sign in."
            )

        with TOKEN_PATH.open("w", encoding="utf-8") as token_file:
            token_file.write(creds.to_json())

    return build("youtube", "v3", credentials=creds)


def clean_title_from_filename(filename: str) -> str:
    """Convert a filename like '01_budget_fallout-clip.mp4' into '01 Budget Fallout Clip'."""
    stem = Path(filename).stem
    cleaned = re.sub(r"[_\-]+", " ", stem).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    title = cleaned.title() if cleaned else "Untitled Video"
    return title[:100]  # YouTube title limit is 100 chars


def get_pending_videos(config: dict[str, Any]) -> list[Path]:
    """Return sorted list of video files waiting to be uploaded."""
    video_folder = Path(config["video_folder"]).expanduser()
    video_folder.mkdir(parents=True, exist_ok=True)

    extensions = {ext.lower() for ext in config.get("supported_extensions", [".mp4", ".mov"])}
    uploaded_log = load_uploaded_log()
    already_uploaded = {entry["filename"] for entry in uploaded_log.get("uploads", [])}

    candidates = [
        p
        for p in video_folder.iterdir()
        if p.is_file()
        and p.suffix.lower() in extensions
        and not p.name.startswith(".")
        and p.name not in already_uploaded
    ]

    sort_order = config.get("sort_order", "oldest_first")
    if sort_order == "newest_first":
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    elif sort_order == "alphabetical":
        candidates.sort(key=lambda p: p.name.lower())
    else:
        candidates.sort(key=lambda p: p.stat().st_mtime)

    return candidates


def resolve_video_metadata(video_path: Path, config: dict[str, Any]) -> tuple[dict[str, Any], Path | None]:
    """Resolve YouTube metadata and optional thumbnail for a video file."""
    sidecar_json = video_path.with_suffix(".json")
    overrides: dict[str, Any] = {}
    if sidecar_json.exists():
        with sidecar_json.open("r", encoding="utf-8") as f:
            overrides = json.load(f)

    title = overrides.get("title") or clean_title_from_filename(video_path.name)
    description = overrides.get("description") or config.get("default_description", "")
    tags = overrides.get("tags") or config.get("default_tags", [])
    category_id = str(overrides.get("category_id") or config.get("category_id", "22"))
    privacy_status = overrides.get("privacy_status") or config.get("privacy_status", "private")
    made_for_kids = overrides.get("made_for_kids", config.get("made_for_kids", False))

    thumbnail_path: Path | None = None
    for ext in THUMBNAIL_EXTENSIONS:
        candidate = video_path.with_suffix(ext)
        if candidate.exists():
            thumbnail_path = candidate
            break

    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": tags,
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": bool(made_for_kids),
        },
    }
    return body, thumbnail_path


def resumable_upload(youtube, video_path: Path, body: dict[str, Any], logger: logging.Logger) -> str:
    """Upload a video using resumable upload with exponential backoff."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    media = MediaFileUpload(str(video_path), chunksize=1024 * 1024 * 8, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    retry = 0
    max_retries = 6

    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                pct = int(status.progress() * 100)
                logger.info("Uploading %s: %d%%", video_path.name, pct)
        except HttpError as err:
            if err.resp.status in RETRIABLE_STATUS_CODES and retry < max_retries:
                retry += 1
                sleep_seconds = random.uniform(1, 2**retry)
                logger.warning(
                    "Retriable HTTP %s on %s. Retrying in %.1fs (%d/%d)...",
                    err.resp.status,
                    video_path.name,
                    sleep_seconds,
                    retry,
                    max_retries,
                )
                time.sleep(sleep_seconds)
            else:
                raise
        except (http.client.HTTPException, OSError) as err:
            if retry < max_retries:
                retry += 1
                sleep_seconds = random.uniform(1, 2**retry)
                logger.warning(
                    "Network error (%s) on %s. Retrying in %.1fs (%d/%d)...",
                    err,
                    video_path.name,
                    sleep_seconds,
                    retry,
                    max_retries,
                )
                time.sleep(sleep_seconds)
            else:
                raise

    video_id = response["id"]
    logger.info("Uploaded %s -> https://youtu.be/%s", video_path.name, video_id)
    return video_id


def upload_thumbnail_if_present(
    youtube, video_id: str, thumbnail_path: Path | None, logger: logging.Logger
) -> None:
    """Upload custom thumbnail if a matching image file exists."""
    if not thumbnail_path:
        return
    from googleapiclient.http import MediaFileUpload

    media = MediaFileUpload(str(thumbnail_path))
    youtube.thumbnails().set(videoId=video_id, media_body=media).execute()
    logger.info("Set custom thumbnail %s for video %s", thumbnail_path.name, video_id)


def archive_uploaded_files(
    video_path: Path, thumbnail_path: Path | None, config: dict[str, Any], logger: logging.Logger
) -> None:
    """Move uploaded video (and optional sidecars) to uploaded_folder if enabled."""
    if not config.get("move_after_upload", True):
        return

    dest_dir = Path(config.get("uploaded_folder", BASE_DIR / "uploaded_videos")).expanduser()
    dest_dir.mkdir(parents=True, exist_ok=True)

    files_to_move = [video_path]
    sidecar_json = video_path.with_suffix(".json")
    if sidecar_json.exists():
        files_to_move.append(sidecar_json)
    if thumbnail_path and thumbnail_path.exists():
        files_to_move.append(thumbnail_path)

    for src in files_to_move:
        dest = dest_dir / src.name
        if dest.exists():
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            dest = dest_dir / f"{src.stem}_{stamp}{src.suffix}"
        shutil.move(str(src), str(dest))
        logger.info("Moved %s -> %s", src.name, dest)


def run_batch(config: dict[str, Any], logger: logging.Logger, dry_run: bool = False) -> None:
    """Process up to quantity_per_run pending videos."""
    quantity = int(config.get("quantity_per_run", 1))
    if quantity <= 0:
        logger.info("quantity_per_run is %d; nothing to upload.", quantity)
        return

    pending = get_pending_videos(config)
    if not pending:
        logger.info("No pending videos found in %s", config["video_folder"])
        return

    batch = pending[:quantity]
    logger.info(
        "Found %d pending video(s). Processing %d (quantity_per_run=%d)%s.",
        len(pending),
        len(batch),
        quantity,
        " [DRY RUN]" if dry_run else "",
    )

    youtube = None if dry_run else get_authenticated_service(logger, allow_interactive=False)
    uploaded_log = load_uploaded_log()

    for video_path in batch:
        body, thumbnail_path = resolve_video_metadata(video_path, config)
        if dry_run:
            logger.info(
                "[DRY RUN] Would upload: %s | Title: '%s' | Privacy: %s | Thumbnail: %s",
                video_path.name,
                body["snippet"]["title"],
                body["status"]["privacyStatus"],
                thumbnail_path.name if thumbnail_path else "None",
            )
            continue

        video_id = resumable_upload(youtube, video_path, body, logger)
        upload_thumbnail_if_present(youtube, video_id, thumbnail_path, logger)

        uploaded_log.setdefault("uploads", []).append(
            {
                "filename": video_path.name,
                "video_id": video_id,
                "url": f"https://youtu.be/{video_id}",
                "title": body["snippet"]["title"],
                "privacy_status": body["status"]["privacyStatus"],
                "uploaded_at": datetime.now().isoformat(timespec="seconds"),
            }
        )
        save_uploaded_log(uploaded_log)
        archive_uploaded_files(video_path, thumbnail_path, config, logger)


def install_schedule(config: dict[str, Any], logger: logging.Logger) -> None:
    """Install a macOS launchd LaunchAgent to run daily at schedule_time."""
    schedule_time = str(config["schedule_time"]).strip()
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", schedule_time)
    if not match:
        raise ValueError(f"Invalid schedule_time '{schedule_time}'. Use 24-hour HH:MM format, e.g. '18:00'.")

    hour = int(match.group(1))
    minute = int(match.group(2))

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LAUNCHD_PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)

    plist_data = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "--run-now"],
        "WorkingDirectory": str(BASE_DIR),
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "StandardOutPath": str(LOG_DIR / "launchd_stdout.log"),
        "StandardErrorPath": str(LOG_DIR / "launchd_stderr.log"),
        "RunAtLoad": False,
    }

    with LAUNCHD_PLIST_PATH.open("wb") as f:
        plistlib.dump(plist_data, f)

    subprocess.run(["launchctl", "unload", str(LAUNCHD_PLIST_PATH)], check=False, capture_output=True)
    subprocess.run(["launchctl", "load", str(LAUNCHD_PLIST_PATH)], check=True)
    logger.info(
        "Installed daily macOS schedule at %02d:%02d (%s)",
        hour,
        minute,
        LAUNCHD_PLIST_PATH,
    )


def uninstall_schedule(logger: logging.Logger) -> None:
    """Remove the macOS launchd LaunchAgent."""
    if LAUNCHD_PLIST_PATH.exists():
        subprocess.run(["launchctl", "unload", str(LAUNCHD_PLIST_PATH)], check=False, capture_output=True)
        LAUNCHD_PLIST_PATH.unlink()
        logger.info("Removed daily schedule: %s", LAUNCHD_PLIST_PATH)
    else:
        logger.info("No schedule installed at %s", LAUNCHD_PLIST_PATH)


def print_status(config: dict[str, Any]) -> None:
    """Print current configuration, auth, queue, and schedule status."""
    pending = get_pending_videos(config)
    print("=== YouTube Auto-Uploader Status ===")
    print(f"Video folder       : {config['video_folder']}")
    print(f"Pending videos     : {len(pending)}")
    print(f"Quantity per run   : {config['quantity_per_run']}")
    print(f"Schedule time      : {config['schedule_time']} (daily)")
    print(f"Default privacy    : {config['privacy_status']}")
    print(f"Client secrets     : {'OK' if CLIENT_SECRETS_PATH.exists() else 'MISSING (client_secrets.json)'}")
    print(f"OAuth token        : {'OK' if TOKEN_PATH.exists() else 'NOT SIGNED IN (run --auth)'}")
    print(f"macOS schedule     : {'INSTALLED' if LAUNCHD_PLIST_PATH.exists() else 'NOT INSTALLED'}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Automate daily YouTube uploads from a local folder.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--auth", action="store_true", help="Sign in to YouTube via browser and save token.json")
    group.add_argument("--run-now", action="store_true", help="Upload up to quantity_per_run videos immediately")
    group.add_argument("--dry-run", action="store_true", help="Preview which videos would be uploaded without uploading")
    group.add_argument("--install-schedule", action="store_true", help="Install daily macOS launchd schedule")
    group.add_argument("--uninstall-schedule", action="store_true", help="Remove daily macOS launchd schedule")
    group.add_argument("--status", action="store_true", help="Show current setup, queue, and schedule status")

    args = parser.parse_args()
    logger = setup_logging()

    try:
        config = load_config()
        if args.auth:
            youtube = get_authenticated_service(logger, allow_interactive=True)
            resp = youtube.channels().list(part="snippet", mine=True).execute()
            items = resp.get("items", [])
            channel_name = items[0]["snippet"]["title"] if items else "Unknown"
            logger.info("Authenticated successfully! Connected channel: %s", channel_name)
        elif args.dry_run:
            run_batch(config, logger, dry_run=True)
        elif args.run_now:
            run_batch(config, logger, dry_run=False)
        elif args.install_schedule:
            install_schedule(config, logger)
        elif args.uninstall_schedule:
            uninstall_schedule(logger)
        elif args.status:
            print_status(config)
    except Exception as exc:
        logger.error("Error: %s", exc)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
