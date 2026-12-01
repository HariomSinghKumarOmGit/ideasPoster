#!/usr/bin/env python3
"""
YouTube Studio Playwright Auto-Uploader (Multi-Channel, Zero API Quota).

Uses persistent Chrome profiles per channel so each channel stays logged in,
reads videos from each channel's local folder, processes in batches (default 15),
and deletes uploaded files locally after YouTube Studio confirms save/publish.
"""

import argparse
import json
import logging
import plistlib
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from shared_ledger import is_uploaded_by, record_shared_upload

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "channels.json"
LOG_DIR = BASE_DIR / "logs"

LAUNCHD_PREFIX = "com.ytstudiobot"
THUMBNAIL_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")

VISIBILITY_RADIO_MAP = {
    "private": "PRIVATE",
    "unlisted": "UNLISTED",
    "public": "PUBLIC",
    "schedule": "SCHEDULE",
}

DAILY_LIMIT_PATTERNS = (
    "daily upload limit",
    "upload limit reached",
    "daily limit reached",
    "maximum number of videos",
    "uploaded too many videos",
    "limit of videos you can upload",
    "reached the limit for",
)


class DailyUploadLimitError(RuntimeError):
    """Raised when YouTube Studio reports that the channel's daily upload limit has been reached."""


def setup_logging() -> logging.Logger:
    """Configure file and console logging."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("yt_studio_bot")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        file_handler = logging.FileHandler(LOG_DIR / "studio_uploader.log", encoding="utf-8")
        file_handler.setFormatter(formatter)
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
        logger.addHandler(stream_handler)
    return logger


def load_config() -> dict[str, Any]:
    """Load channels.json."""
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Config not found: {CONFIG_PATH}")
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_config(config: dict[str, Any]) -> None:
    """Persist channels.json."""
    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)


def compute_publish_datetime(channel_cfg: dict[str, Any], slot_index: int) -> datetime | None:
    """Compute scheduled publish datetime for a given slot index."""
    if str(channel_cfg.get("visibility", "")).lower() != "schedule":
        return None
    start_str = str(channel_cfg.get("publish_start_date", "")).strip()
    slots = [str(s).strip() for s in channel_cfg.get("publish_slots", []) if str(s).strip()]
    if not start_str or not slots:
        raise ValueError("Schedule mode requires 'publish_start_date' (YYYY-MM-DD) and 'publish_slots' (e.g. ['15:00', '18:00']).")

    start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
    day_offset = slot_index // len(slots)
    time_str = slots[slot_index % len(slots)]
    hour, minute = map(int, time_str.split(":"))
    target_date = start_date + timedelta(days=day_offset)
    return datetime(target_date.year, target_date.month, target_date.day, hour, minute)


def clean_title_from_filename(filename: str) -> str:
    """Convert filename into a clean YouTube title."""
    stem = Path(filename).stem
    cleaned = re.sub(r"[_\-]+", " ", stem).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned.title() if cleaned else "Untitled Video")[:100]


def get_pending_videos(
    channel_cfg: dict[str, Any], extensions: set[str], channel_id: str | None = None
) -> list[Path]:
    """Return sorted list of video files in the channel's folder."""
    folder = Path(channel_cfg["video_folder"]).expanduser()
    folder.mkdir(parents=True, exist_ok=True)

    videos = [
        p
        for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in extensions and not p.name.startswith(".")
    ]

    if channel_id and str(channel_cfg.get("after_upload", "")).lower() == "shared_delete":
        profile_key = f"youtube:{channel_id}"
        videos = [p for p in videos if not is_uploaded_by(folder, p, profile_key)]

    sort_order = channel_cfg.get("sort_order", "oldest_first")
    if sort_order == "newest_first":
        videos.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    elif sort_order == "alphabetical":
        videos.sort(key=lambda p: p.name.lower())
    else:
        videos.sort(key=lambda p: p.stat().st_mtime)
    return videos


def get_thumbnails_in_folder(folder_path: str | Path | None) -> list[Path]:
    """Return sorted thumbnail image files in a folder, or [] if missing/empty."""
    if not folder_path:
        return []
    folder = Path(folder_path).expanduser()
    if not folder.exists() or not folder.is_dir():
        return []
    exts = {e.lower() for e in THUMBNAIL_EXTENSIONS}
    thumbs = [
        p
        for p in folder.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in exts
    ]
    thumbs.sort(key=lambda p: p.name.lower())
    return thumbs


def resolve_metadata(video_path: Path, channel_cfg: dict[str, Any]) -> tuple[dict[str, Any], Path | None]:
    """Resolve title, description, visibility, and optional thumbnail."""
    sidecar = video_path.with_suffix(".json")
    overrides: dict[str, Any] = {}
    if sidecar.exists():
        with sidecar.open("r", encoding="utf-8") as f:
            overrides = json.load(f)

    thumbnail: Path | None = None
    thumb_folder = str(channel_cfg.get("thumbnail_folder") or "").strip()
    if thumb_folder:
        thumbs = get_thumbnails_in_folder(thumb_folder)
        if thumbs:
            # Prefer exact filename stem match, otherwise pick the first available thumbnail
            matched = next((p for p in thumbs if p.stem == video_path.stem), None)
            thumbnail = matched or thumbs[0]
        # If thumbnail_folder is empty or missing, skip thumbnail (thumbnail remains None)
    else:
        for ext in THUMBNAIL_EXTENSIONS:
            candidate = video_path.with_suffix(ext)
            if candidate.exists():
                thumbnail = candidate
                break

    meta = {
        "title": (overrides.get("title") or clean_title_from_filename(video_path.name))[:100],
        "description": (overrides.get("description") or channel_cfg.get("default_description", ""))[:5000],
        "visibility": str(overrides.get("visibility") or channel_cfg.get("visibility", "private")).lower(),
        "made_for_kids": bool(overrides.get("made_for_kids", channel_cfg.get("made_for_kids", False))),
    }
    return meta, thumbnail


def record_upload(channel_id: str, video_path: Path, meta: dict[str, Any]) -> None:
    """Append upload record to per-channel JSON log."""
    log_path = LOG_DIR / f"{channel_id}_uploaded.json"
    data: dict[str, Any] = {"uploads": []}
    if log_path.exists():
        with log_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    data.setdefault("uploads", []).append(
        {
            "filename": video_path.name,
            "title": meta["title"],
            "visibility": meta["visibility"],
            "uploaded_at": datetime.now().isoformat(timespec="seconds"),
        }
    )
    with log_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def cleanup_local_files(
    video_path: Path,
    thumbnail: Path | None,
    channel_cfg: dict[str, Any],
    logger: logging.Logger,
    channel_id: str | None = None,
) -> None:
    """Delete or move local video (and sidecars) after confirmed upload."""
    action = channel_cfg.get("after_upload", "delete").lower()
    if action == "keep":
        return

    files = [video_path]
    sidecar = video_path.with_suffix(".json")
    if sidecar.exists():
        files.append(sidecar)
    if thumbnail and thumbnail.exists():
        files.append(thumbnail)

    if action == "shared_delete" and channel_id:
        ready, _, missing = record_shared_upload(
            channel_cfg["video_folder"], video_path, f"youtube:{channel_id}"
        )
        if not ready:
            logger.info(
                "[%s] Kept shared file '%s' on disk — waiting for: %s",
                channel_id,
                video_path.name,
                ", ".join(missing),
            )
            return
        for f in files:
            f.unlink(missing_ok=True)
            logger.info("[%s] Deleted shared file (all platforms uploaded): %s", channel_id, f.name)
        return

    if action == "delete":
        for f in files:
            f.unlink(missing_ok=True)
            logger.info("Deleted local file: %s", f.name)
    elif action == "move":
        dest_dir = Path(channel_cfg.get("uploaded_folder", video_path.parent / "uploaded")).expanduser()
        dest_dir.mkdir(parents=True, exist_ok=True)
        for f in files:
            shutil.move(str(f), str(dest_dir / f.name))
            logger.info("Moved local file: %s -> %s", f.name, dest_dir)


def launch_profile_context(playwright, profile_dir: Path, browser_channel: str, headless: bool):
    """Launch a persistent Chrome context for a specific channel profile."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir),
        channel=browser_channel,
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
        viewport={"width": 1280, "height": 860},
    )


def login_channel(channel_id: str, config: dict[str, Any], logger: logging.Logger) -> None:
    """Open Chrome with the channel's profile so the user can sign in once."""
    from playwright.sync_api import sync_playwright

    channel_cfg = config["channels"][channel_id]
    profile_dir = Path(channel_cfg["profile_dir"]).expanduser()
    browser_channel = config.get("browser_channel", "chrome")

    logger.info("Opening Chrome for '%s' (%s)...", channel_id, channel_cfg.get("name", channel_id))
    with sync_playwright() as p:
        context = launch_profile_context(p, profile_dir, browser_channel, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://studio.youtube.com", wait_until="domcontentloaded")
        print(f"\n>>> Sign into YouTube for '{channel_id}' in the opened Chrome window.")
        print(">>> Once YouTube Studio loads, press ENTER here in Terminal to save the session...")
        input()
        context.close()
    logger.info("Saved browser session for '%s' at %s", channel_id, profile_dir)


def _dismiss_blocking_dialogs(page, force_remove_surveys: bool = False) -> None:
    """Dismiss non-upload Studio promo/welcome overlays and Google survey popups if present."""
    for sel in (
        "ytcp-warm-welcome-dialog #dismiss-button",
        "ytcp-feature-discovery-dialog #dismiss-button",
        "ytcp-upsell-dialog #dismiss-button",
    ):
        btn = page.locator(sel).first
        if btn.count() > 0 and btn.is_visible():
            try:
                btn.click(timeout=2000)
                time.sleep(0.4)
            except Exception:
                pass

    survey_iframe = page.locator("#google-hats-survey").first
    if survey_iframe.count() > 0 and survey_iframe.is_visible():
        try:
            frame = page.frame_locator("#google-hats-survey")
            close_survey = frame.locator(
                "button[aria-label*='Close' i], button[aria-label*='Dismiss' i], "
                "button:has-text('No thanks'), [role='button'][aria-label*='Close' i]"
            ).first
            if close_survey.count() > 0 and close_survey.is_visible():
                close_survey.click(timeout=2000)
                time.sleep(0.4)
        except Exception:
            pass
        if force_remove_surveys:
            try:
                page.evaluate(
                    "document.querySelectorAll('#google-hats-survey, .hats-survey-container').forEach(el => el.remove());"
                )
                time.sleep(0.2)
            except Exception:
                pass


def _safe_click(page, locator, timeout: int = 20000) -> None:
    """Click locator, clearing any Google survey or promo overlay that intercepts pointer events."""
    _dismiss_blocking_dialogs(page)
    try:
        locator.click(timeout=timeout)
    except Exception:
        _dismiss_blocking_dialogs(page, force_remove_surveys=True)
        locator.click(timeout=timeout)


def _first_visible(page, selector: str):
    """Return the first currently visible locator match for selector, or None."""
    matches = page.locator(selector)
    for idx in range(matches.count()):
        item = matches.nth(idx)
        try:
            if item.is_visible():
                return item
        except Exception:
            continue
    return None


def _is_dialog_open(page, selector: str) -> bool:
    """Return True if any matching dialog element is currently visible."""
    return _first_visible(page, selector) is not None


def _detect_daily_limit_error(page) -> str | None:
    """Return visible YouTube Studio daily upload limit error text if present, else None."""
    error_selector = (
        "ytcp-uploads-file-picker .error-short, "
        "ytcp-uploads-file-picker #error-message, "
        "ytcp-uploads-dialog .error-short, "
        "ytcp-uploads-dialog #error-message, "
        "ytcp-uploads-dialog .error-area, "
        "ytcp-uploads-dialog [role='alert'], "
        "tp-yt-paper-dialog .error-short, "
        "tp-yt-paper-dialog #error-message"
    )
    matches = page.locator(error_selector)
    for idx in range(matches.count()):
        el = matches.nth(idx)
        try:
            if not el.is_visible():
                continue
            text = (el.inner_text() or "").strip()
        except Exception:
            continue
        lower = text.lower()
        if any(pat in lower for pat in DAILY_LIMIT_PATTERNS):
            return text
    return None


def _open_upload_dialog(page, channel_id: str) -> None:
    """Wait for YouTube Studio to load and open the video upload dialog."""
    entry_locator = page.locator(
        "ytcp-button.ytcpAppHeaderCreateIcon, "
        "#create-icon, "
        "ytcp-button#create-icon, "
        "ytcp-icon-button#upload-icon"
    ).first

    deadline = time.time() + 45
    while time.time() < deadline:
        if any(host in page.url for host in ("accounts.google.com", "accounts.youtube.com")):
            raise RuntimeError(
                f"Channel '{channel_id}' is not signed in. Click 'Sign In Chrome' or run: "
                f"python3 studio_uploader.py --login --channel {channel_id}"
            )
        if entry_locator.count() > 0 and entry_locator.is_visible():
            break
        time.sleep(0.5)
    else:
        entry_locator.wait_for(state="visible", timeout=5000)

    _dismiss_blocking_dialogs(page)
    time.sleep(3.0)

    create_btn = page.locator(
        "ytcp-button.ytcpAppHeaderCreateIcon, "
        "#create-icon, "
        "ytcp-button#create-icon, "
        "button[aria-label='Create']"
    ).first
    upload_icon = page.locator("ytcp-icon-button#upload-icon").first

    if create_btn.count() > 0 and create_btn.is_visible():
        _safe_click(page, create_btn)
        time.sleep(1.5)
        upload_menu_item = page.locator(
            'tp-yt-paper-item[test-id="upload"], tp-yt-paper-item#text-item-0'
        ).first
        upload_menu_item.wait_for(state="visible", timeout=15000)
        upload_menu_item.click()
        time.sleep(2.0)
    else:
        upload_icon.wait_for(state="visible", timeout=15000)
        upload_icon.click()
        time.sleep(2.0)


def _wait_until_enabled(locator, timeout_sec: float = 10.0) -> None:
    """Wait briefly for a Studio button (e.g., Next) to become enabled."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        disabled = locator.get_attribute("disabled")
        aria_disabled = locator.get_attribute("aria-disabled")
        if disabled is None and aria_disabled != "true":
            return
        time.sleep(0.25)


def _confirm_and_close_upload(page, channel_id: str, video_name: str, logger: logging.Logger) -> None:
    """Handle pre-check warnings ('Got it' / 'Publish anyway'), confirmation dialogs, and settle delay."""
    precheck_btn_selector = (
        "ytcp-prechecks-warning-dialog #primary-action-button, "
        "ytcp-prechecks-warning-dialog ytcp-button:has-text('Got it'), "
        "ytcp-prechecks-warning-dialog button:has-text('Got it'), "
        "ytcp-prechecks-warning-dialog ytcp-button:has-text('Publish anyway'), "
        "ytcp-prechecks-warning-dialog button:has-text('Publish anyway'), "
        "ytcp-prechecks-warning-dialog ytcp-button:has-text('Schedule anyway'), "
        "ytcp-prechecks-warning-dialog button:has-text('Schedule anyway'), "
        "tp-yt-paper-dialog:has-text('still checking') ytcp-button:has-text('Got it'), "
        "tp-yt-paper-dialog:has-text('still checking') button:has-text('Got it'), "
        "tp-yt-paper-dialog ytcp-button:has-text('Publish anyway'), "
        "tp-yt-paper-dialog button:has-text('Publish anyway')"
    )
    close_selector = (
        "ytcp-uploads-still-processing-dialog #close-button, "
        "ytcp-uploads-still-processing-dialog ytcp-button:has-text('Close'), "
        "ytcp-uploads-still-processing-dialog button:has-text('Close'), "
        "ytcp-video-share-dialog #close-button, "
        "ytcp-video-share-dialog ytcp-button:has-text('Close'), "
        "ytcp-video-share-dialog button:has-text('Close'), "
        "tp-yt-paper-dialog:has-text('Video scheduled') #close-button, "
        "tp-yt-paper-dialog:has-text('Video published') #close-button, "
        "tp-yt-paper-dialog:has-text('Video saved') #close-button, "
        "tp-yt-paper-dialog:has-text('Video processing') #close-button"
    )
    open_dialog_selector = (
        "ytcp-uploads-dialog tp-yt-paper-dialog#dialog, "
        "ytcp-prechecks-warning-dialog tp-yt-paper-dialog#dialog, "
        "ytcp-uploads-still-processing-dialog tp-yt-paper-dialog#dialog, "
        "ytcp-video-share-dialog tp-yt-paper-dialog#dialog"
    )

    time.sleep(3.0)
    deadline = time.time() + 90
    confirmed_saved = False

    while time.time() < deadline:
        precheck_btn = _first_visible(page, precheck_btn_selector)
        if precheck_btn is not None:
            logger.info("[%s] Confirming content check prompt...", channel_id)
            time.sleep(2.0)
            precheck_btn.click()
            time.sleep(4.0)
            continue

        close_btn = _first_visible(page, close_selector)
        if close_btn is not None:
            time.sleep(2.0)
            close_btn.click()
            confirmed_saved = True
            time.sleep(3.0)
            break

        if not _is_dialog_open(page, open_dialog_selector):
            confirmed_saved = True
            break

        limit_msg = _detect_daily_limit_error(page)
        if limit_msg:
            raise DailyUploadLimitError(limit_msg)

        time.sleep(1.0)

    # Wait for the upload dialog to disappear completely before continuing
    close_wait_deadline = time.time() + 20
    while time.time() < close_wait_deadline:
        if not _is_dialog_open(page, open_dialog_selector):
            break
        # Handle any follow-up close button if one appeared after pre-check confirm
        close_btn = _first_visible(page, close_selector)
        if close_btn is not None:
            time.sleep(1.5)
            close_btn.click()
            confirmed_saved = True
            time.sleep(2.5)
            continue
        time.sleep(0.5)

    if not confirmed_saved or _is_dialog_open(page, "ytcp-uploads-dialog tp-yt-paper-dialog#dialog"):
        raise RuntimeError(
            f"Upload dialog did not finish saving/closing for '{video_name}'; keeping local file."
        )

    # Give YouTube Studio ample settle time before starting the next upload
    time.sleep(8.0)


def _infer_date_format(sample: str) -> str | None:
    """Infer strftime date format from a YouTube Studio date input/trigger sample."""
    text = (sample or "").strip()
    if re.fullmatch(r"\d{1,2}\s+[A-Za-z]{3,}\s+\d{4}", text):
        return "%-d %b %Y"
    if re.fullmatch(r"[A-Za-z]{3,}\s+\d{1,2},\s+\d{4}", text):
        return "%b %-d, %Y"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return "%Y-%m-%d"
    if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", text):
        return "%d/%m/%Y"
    return None


def _set_schedule_datetime(
    page,
    channel_id: str,
    publish_dt: datetime,
    channel_cfg: dict[str, Any],
    logger: logging.Logger,
) -> None:
    """Set schedule date and time in YouTube Studio, adapting to channel/account locale."""
    date_trigger = page.locator("#datepicker-trigger").first
    if not (date_trigger.count() > 0 and date_trigger.is_visible()):
        expand_sched = page.locator("#second-container-expand-button").first
        legacy_sched = page.locator('tp-yt-paper-radio-button[name="SCHEDULE"], #schedule-radio-button').first
        if expand_sched.count() > 0 and expand_sched.is_visible():
            expand_sched.scroll_into_view_if_needed()
            expand_sched.click()
        elif legacy_sched.count() > 0 and legacy_sched.is_visible():
            legacy_sched.click()
        else:
            page.locator("#second-container").first.click()
        time.sleep(1.5)

    date_trigger.wait_for(state="visible", timeout=15000)
    date_trigger.scroll_into_view_if_needed()
    trigger_sample = (date_trigger.inner_text() or "").strip()
    date_trigger.click()

    date_input = page.locator("ytcp-date-picker input").first
    date_input.wait_for(state="visible", timeout=10000)
    input_sample = (date_input.input_value() or "").strip()

    preferred_date_fmt = str(channel_cfg.get("date_format", "")).strip()
    inferred_fmt = _infer_date_format(input_sample) or _infer_date_format(trigger_sample)
    candidate_formats: list[str] = []
    for fmt in (
        preferred_date_fmt,
        inferred_fmt,
        "%b %-d, %Y",
        "%-d %b %Y",
        "%d %b %Y",
        "%d/%m/%Y",
        "%m/%d/%Y",
        "%Y-%m-%d",
    ):
        if fmt and fmt not in candidate_formats:
            candidate_formats.append(fmt)

    chosen_date_str = ""
    date_applied = False
    for fmt in candidate_formats:
        date_str = publish_dt.strftime(fmt)
        date_input.click()
        page.keyboard.press("Meta+A")
        page.keyboard.press("Backspace")
        date_input.fill(date_str)
        page.keyboard.press("Enter")
        time.sleep(1.0)

        if not date_input.is_visible():
            chosen_date_str = date_str
            date_applied = True
            break

        picker_text = (page.locator("ytcp-date-picker").first.inner_text() or "").lower()
        if "invalid" in picker_text:
            continue

        # Date was valid but picker stayed open; dismiss it and verify
        page.keyboard.press("Escape")
        time.sleep(0.5)
        if not date_input.is_visible():
            chosen_date_str = date_str
            date_applied = True
            break

    if not date_applied:
        raise RuntimeError(
            f"Could not apply schedule date {publish_dt.strftime('%Y-%m-%d')} "
            f"(tried formats: {candidate_formats}; sample='{input_sample or trigger_sample}')."
        )

    time_input = page.locator("#time-of-day-container input").first
    time_input.wait_for(state="visible", timeout=10000)
    existing_time = (time_input.input_value() or "").strip()
    preferred_time_fmt = str(channel_cfg.get("time_format", "")).strip()
    if preferred_time_fmt:
        time_fmt = preferred_time_fmt
    elif "am" in existing_time.lower() or "pm" in existing_time.lower():
        time_fmt = "%-I:%M %p"
    elif re.fullmatch(r"\d{1,2}:\d{2}", existing_time):
        time_fmt = "%H:%M"
    else:
        time_fmt = "%-I:%M %p"

    time_str = publish_dt.strftime(time_fmt)
    time_input.click()
    page.keyboard.press("Meta+A")
    page.keyboard.press("Backspace")
    time_input.fill(time_str)
    page.keyboard.press("Enter")
    time.sleep(1.5)
    logger.info("[%s] Scheduled publish for %s at %s", channel_id, chosen_date_str, time_str)


def upload_single_video(
    page,
    channel_id: str,
    video_path: Path,
    meta: dict[str, Any],
    thumbnail: Path | None,
    logger: logging.Logger,
    publish_dt: datetime | None = None,
    channel_cfg: dict[str, Any] | None = None,
) -> None:
    """Drive YouTube Studio UI to upload and save one video."""
    # Avoid reloading Studio between videos if already on studio.youtube.com with no open dialog
    if "studio.youtube.com" not in page.url or _is_dialog_open(
        page, "ytcp-uploads-dialog tp-yt-paper-dialog#dialog"
    ):
        page.goto("https://studio.youtube.com", wait_until="domcontentloaded", timeout=60000)

    _open_upload_dialog(page, channel_id)

    # Set video file on the file input
    file_input = page.locator(
        'ytcp-uploads-file-picker input[type="file"], input[type="file"][name="Filedata"]'
    ).first
    file_input.wait_for(state="attached", timeout=20000)
    file_input.set_input_files(str(video_path))
    logger.info("[%s] Uploading %s...", channel_id, video_path.name)

    # Wait for Details step (or detect YouTube's daily upload limit immediately)
    title_box = page.locator(
        "#title-textarea #textbox, ytcp-video-title #textbox, #title-textbox #textbox"
    ).first
    details_deadline = time.time() + 90
    while time.time() < details_deadline:
        if title_box.count() > 0 and title_box.is_visible():
            break
        limit_msg = _detect_daily_limit_error(page)
        if limit_msg:
            raise DailyUploadLimitError(limit_msg)
        time.sleep(0.5)
    else:
        title_box.wait_for(state="visible", timeout=5000)
    time.sleep(4.0)

    safe_title = re.sub(r"[<>]", "", meta["title"]).replace("\n", " ").strip()[:100] or "Untitled Video"
    title_box.click()
    page.keyboard.press("Meta+A")
    page.keyboard.press("Backspace")
    title_box.fill(safe_title)
    time.sleep(1.0)

    if meta["description"]:
        desc_box = page.locator(
            "#description-textarea #textbox, ytcp-video-description #textbox, #description-textbox #textbox"
        ).first
        desc_box.wait_for(state="visible", timeout=15000)
        desc_box.scroll_into_view_if_needed()
        desc_box.click()
        page.keyboard.press("Meta+A")
        page.keyboard.press("Backspace")
        desc_box.fill(meta["description"])
        time.sleep(1.0)

    if thumbnail:
        thumb_input = page.locator(
            'ytcp-thumbnail-uploader input#file-loader[type="file"], input#file-loader[type="file"]'
        ).first
        if thumb_input.count() > 0 and thumb_input.is_enabled():
            thumb_input.set_input_files(str(thumbnail))
            logger.info("[%s] Attached thumbnail: %s", channel_id, thumbnail.name)
            time.sleep(1.5)

    # Made for kids selection
    kids_name = "VIDEO_MADE_FOR_KIDS_MFK" if meta["made_for_kids"] else "VIDEO_MADE_FOR_KIDS_NOT_MFK"
    kids_radio = page.locator(f'tp-yt-paper-radio-button[name="{kids_name}"]').first
    kids_radio.wait_for(state="visible", timeout=15000)
    kids_radio.scroll_into_view_if_needed()
    kids_radio.click()
    time.sleep(1.5)

    # Step through Next -> Video elements -> Checks -> Visibility
    done_btn = page.locator("#done-button").first
    next_btn = page.locator("#next-button").first
    for _ in range(4):
        if done_btn.count() > 0 and done_btn.is_visible():
            break
        next_btn.wait_for(state="visible", timeout=20000)
        _wait_until_enabled(next_btn, timeout_sec=10.0)
        _safe_click(page, next_btn)
        time.sleep(2.0)
    done_btn.wait_for(state="visible", timeout=20000)

    # Set visibility (or Schedule)
    if meta["visibility"] == "schedule" and publish_dt is not None:
        _set_schedule_datetime(page, channel_id, publish_dt, channel_cfg or {}, logger)
    else:
        vis_name = VISIBILITY_RADIO_MAP.get(meta["visibility"], "PRIVATE")
        vis_radio = page.locator(f'tp-yt-paper-radio-button[name="{vis_name}"]').first
        if not (vis_radio.count() > 0 and vis_radio.is_visible()):
            expand_first = page.locator("#first-container-expand-button").first
            if expand_first.count() > 0 and expand_first.is_visible():
                expand_first.click()
                time.sleep(1.0)
        vis_radio.wait_for(state="visible", timeout=20000)
        vis_radio.scroll_into_view_if_needed()
        vis_radio.click()
        time.sleep(1.5)

    # Wait until upload completes before clicking Save/Publish/Schedule
    deadline = time.time() + 1800
    while time.time() < deadline:
        disabled = done_btn.get_attribute("disabled")
        aria_disabled = done_btn.get_attribute("aria-disabled")
        progress_text = ""
        progress_el = page.locator("span.progress-label").first
        if progress_el.count() > 0:
            progress_text = (progress_el.text_content() or "").lower()
        still_uploading = ("uploading" in progress_text) or ("% uploaded" in progress_text)
        if disabled is None and aria_disabled != "true" and not still_uploading:
            break
        limit_msg = _detect_daily_limit_error(page)
        if limit_msg:
            raise DailyUploadLimitError(limit_msg)
        time.sleep(3)

    if done_btn.get_attribute("disabled") is not None or done_btn.get_attribute("aria-disabled") == "true":
        raise RuntimeError(
            f"YouTube Studio did not enable the Save/Schedule button for '{video_path.name}' "
            "(check date/time or upload status)."
        )

    time.sleep(1.5)
    _safe_click(page, done_btn)
    _confirm_and_close_upload(page, channel_id, video_path.name, logger)
    logger.info("[%s] Saved '%s' (%s)", channel_id, safe_title, meta["visibility"])


def _latest_scheduled_date_from_log(channel_id: str):
    """Return the latest scheduled date from <channel_id>_uploaded.json if available."""
    log_path = LOG_DIR / f"{channel_id}_uploaded.json"
    if not log_path.exists():
        return None
    try:
        with log_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    latest = None
    for entry in data.get("uploads", []):
        vis = str(entry.get("visibility", ""))
        m = re.search(r"schedule\s*\((\d{4}-\d{2}-\d{2})", vis)
        if m:
            d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            if latest is None or d > latest:
                latest = d
    return latest


def advance_publish_start_date_after_daily_limit(
    channel_id: str,
    config: dict[str, Any],
    last_scheduled_dt: datetime | None,
    slot_index: int,
    logger: logging.Logger,
    reason: str,
) -> str | None:
    """Advance publish_start_date to (last scheduled date + 1 day) and reset schedule_slot_index."""
    channel_cfg = config["channels"][channel_id]
    if str(channel_cfg.get("visibility", "")).lower() != "schedule":
        return None

    last_date = None
    if last_scheduled_dt is not None:
        last_date = last_scheduled_dt.date()
    elif slot_index > 0:
        prev_dt = compute_publish_datetime(channel_cfg, slot_index - 1)
        if prev_dt is not None:
            last_date = prev_dt.date()

    if last_date is None:
        last_date = _latest_scheduled_date_from_log(channel_id)

    if last_date is None:
        start_str = str(channel_cfg.get("publish_start_date", "")).strip()
        if not start_str:
            return None
        last_date = datetime.strptime(start_str, "%Y-%m-%d").date()

    new_start_date = (last_date + timedelta(days=1)).strftime("%Y-%m-%d")
    channel_cfg["publish_start_date"] = new_start_date
    channel_cfg["schedule_slot_index"] = 0
    save_config(config)
    logger.warning(
        "[%s] %s Updated publish_start_date to %s (last scheduled %s + 1 day) and reset schedule_slot_index to 0.",
        channel_id,
        reason,
        new_start_date,
        last_date.strftime("%Y-%m-%d"),
    )
    return new_start_date


def run_channel(channel_id: str, config: dict[str, Any], logger: logging.Logger, dry_run: bool = False) -> None:
    """Process batches of batch_size up to quantity_per_run for one channel."""
    channel_cfg = config["channels"][channel_id]
    extensions = {e.lower() for e in config.get("supported_extensions", [".mp4", ".mov"])}
    batch_size = int(config.get("batch_size", 15))
    quantity = int(channel_cfg.get("quantity_per_run", 70))

    pending = get_pending_videos(channel_cfg, extensions, channel_id=channel_id)
    if not pending:
        logger.info("[%s] No pending videos in %s", channel_id, channel_cfg["video_folder"])
        return

    target_videos = pending[:quantity]
    total_batches = (len(target_videos) + batch_size - 1) // batch_size
    logger.info(
        "[%s] %d pending video(s); processing %d in %d batch(es) of %d%s.",
        channel_id,
        len(pending),
        len(target_videos),
        total_batches,
        batch_size,
        " [DRY RUN]" if dry_run else "",
    )

    slot_index = int(channel_cfg.get("schedule_slot_index", 0))

    if dry_run:
        offset = 0
        for idx in range(0, len(target_videos), batch_size):
            batch = target_videos[idx : idx + batch_size]
            batch_num = (idx // batch_size) + 1
            logger.info("[%s] Batch %d/%d (%d videos):", channel_id, batch_num, total_batches, len(batch))
            for vp in batch:
                meta, thumb = resolve_metadata(vp, channel_cfg)
                pub_dt = compute_publish_datetime(channel_cfg, slot_index + offset)
                offset += 1
                sched_info = f" -> Publish: {pub_dt.strftime('%Y-%m-%d %I:%M %p')}" if pub_dt else ""
                logger.info(
                    "  - %s | Title: '%s' | Visibility: %s%s | After: %s | Thumb: %s",
                    vp.name,
                    meta["title"],
                    meta["visibility"],
                    sched_info,
                    channel_cfg.get("after_upload", "delete"),
                    thumb.name if thumb else "None",
                )
        return

    from playwright.sync_api import sync_playwright

    profile_dir = Path(channel_cfg["profile_dir"]).expanduser()
    browser_channel = config.get("browser_channel", "chrome")
    headless = bool(config.get("headless", False))

    with sync_playwright() as p:
        context = launch_profile_context(p, profile_dir, browser_channel, headless=headless)
        page = context.pages[0] if context.pages else context.new_page()
        last_scheduled_dt: datetime | None = None
        uploaded_count = 0
        hit_youtube_daily_limit = False
        try:
            for idx in range(0, len(target_videos), batch_size):
                batch = target_videos[idx : idx + batch_size]
                batch_num = (idx // batch_size) + 1
                logger.info("[%s] Starting batch %d/%d (%d videos)...", channel_id, batch_num, total_batches, len(batch))
                for vp in batch:
                    meta, thumb = resolve_metadata(vp, channel_cfg)
                    pub_dt = compute_publish_datetime(channel_cfg, slot_index)
                    try:
                        upload_single_video(
                            page,
                            channel_id,
                            vp,
                            meta,
                            thumb,
                            logger,
                            publish_dt=pub_dt,
                            channel_cfg=channel_cfg,
                        )
                        uploaded_count += 1
                        if pub_dt:
                            last_scheduled_dt = pub_dt
                            meta["visibility"] = f"schedule ({pub_dt.strftime('%Y-%m-%d %H:%M')})"
                            slot_index += 1
                            channel_cfg["schedule_slot_index"] = slot_index
                            save_config(config)
                        record_upload(channel_id, vp, meta)
                        cleanup_local_files(vp, thumb, channel_cfg, logger, channel_id=channel_id)
                    except DailyUploadLimitError as exc:
                        hit_youtube_daily_limit = True
                        advance_publish_start_date_after_daily_limit(
                            channel_id,
                            config,
                            last_scheduled_dt,
                            slot_index,
                            logger,
                            reason=f"Daily upload limit hit ({exc}).",
                        )
                        break
                    except Exception as exc:
                        shot = LOG_DIR / f"error_{channel_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                        try:
                            page.screenshot(path=str(shot))
                        except Exception:
                            shot = None
                        logger.error("[%s] Failed on %s: %s (screenshot: %s)", channel_id, vp.name, exc, shot)
                        raise
                if hit_youtube_daily_limit:
                    break
            else:
                if uploaded_count >= quantity and len(pending) > quantity:
                    advance_publish_start_date_after_daily_limit(
                        channel_id,
                        config,
                        last_scheduled_dt,
                        slot_index,
                        logger,
                        reason=f"Daily quantity limit ({quantity}) reached.",
                    )
        finally:
            context.close()


def plist_path_for(channel_id: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_PREFIX}.{channel_id}.plist"


def install_schedules(channel_ids: list[str], config: dict[str, Any], logger: logging.Logger) -> None:
    """Install daily macOS launchd schedules for selected channels."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for cid in channel_ids:
        sched = str(config["channels"][cid]["schedule_time"]).strip()
        match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", sched)
        if not match:
            raise ValueError(f"Invalid schedule_time '{sched}' for {cid}. Use 24-hour HH:MM.")
        hour, minute = int(match.group(1)), int(match.group(2))

        plist_path = plist_path_for(cid)
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_data = {
            "Label": f"{LAUNCHD_PREFIX}.{cid}",
            "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "--run-now", "--channel", cid],
            "WorkingDirectory": str(BASE_DIR),
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "StandardOutPath": str(LOG_DIR / f"launchd_{cid}_stdout.log"),
            "StandardErrorPath": str(LOG_DIR / f"launchd_{cid}_stderr.log"),
            "RunAtLoad": False,
        }
        with plist_path.open("wb") as f:
            plistlib.dump(plist_data, f)
        subprocess.run(["launchctl", "unload", str(plist_path)], check=False, capture_output=True)
        subprocess.run(["launchctl", "load", str(plist_path)], check=True)
        logger.info("[%s] Installed daily schedule at %02d:%02d (%s)", cid, hour, minute, plist_path)


def uninstall_schedules(channel_ids: list[str], logger: logging.Logger) -> None:
    """Remove daily macOS launchd schedules for selected channels."""
    for cid in channel_ids:
        plist_path = plist_path_for(cid)
        if plist_path.exists():
            subprocess.run(["launchctl", "unload", str(plist_path)], check=False, capture_output=True)
            plist_path.unlink()
            logger.info("[%s] Uninstalled schedule (%s)", cid, plist_path)


def print_status(config: dict[str, Any]) -> None:
    """Show status for all configured channels."""
    extensions = {e.lower() for e in config.get("supported_extensions", [".mp4", ".mov"])}
    print(f"=== YouTube Studio Bot Status (batch_size={config.get('batch_size', 15)}) ===")
    for cid, cfg in config["channels"].items():
        pending = get_pending_videos(cfg, extensions, channel_id=cid)
        profile_ok = Path(cfg["profile_dir"]).expanduser().exists()
        sched_ok = plist_path_for(cid).exists()
        print(
            f"\n[{cid}] {cfg.get('name', cid)}\n"
            f"  Folder        : {cfg['video_folder']}\n"
            f"  Pending       : {len(pending)} video(s)\n"
            f"  Quantity/run  : {cfg.get('quantity_per_run', 70)}\n"
            f"  After upload  : {cfg.get('after_upload', 'delete')}\n"
            f"  Schedule      : {cfg['schedule_time']} ({'INSTALLED' if sched_ok else 'NOT INSTALLED'})\n"
            f"  Chrome profile: {'INITIALIZED' if profile_ok else 'NOT LOGGED IN (run --login)'}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-channel YouTube Studio Playwright uploader.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--login", action="store_true", help="Open Chrome to sign into a channel profile")
    action.add_argument("--run-now", action="store_true", help="Upload videos now")
    action.add_argument("--dry-run", action="store_true", help="Preview batches without opening Chrome or deleting")
    action.add_argument("--install-schedule", action="store_true", help="Install daily macOS schedule")
    action.add_argument("--uninstall-schedule", action="store_true", help="Remove daily macOS schedule")
    action.add_argument("--status", action="store_true", help="Show status for all channels")

    target = parser.add_mutually_exclusive_group()
    target.add_argument("--channel", help="Channel ID from channels.json (e.g., channel_1)")
    target.add_argument("--all", action="store_true", help="Run for all channels in channels.json")

    args = parser.parse_args()
    logger = setup_logging()

    try:
        config = load_config()
        all_ids = list(config["channels"].keys())

        if args.status:
            print_status(config)
            return 0

        if args.channel:
            if args.channel not in config["channels"]:
                raise ValueError(f"Unknown channel '{args.channel}'. Available: {', '.join(all_ids)}")
            selected = [args.channel]
        elif args.all:
            selected = all_ids
        else:
            raise ValueError("Specify --channel <id> or --all.")

        if args.login:
            if len(selected) != 1:
                raise ValueError("Use --login with a single --channel <id> at a time.")
            login_channel(selected[0], config, logger)
        elif args.dry_run:
            for cid in selected:
                run_channel(cid, config, logger, dry_run=True)
        elif args.run_now:
            for cid in selected:
                run_channel(cid, config, logger, dry_run=False)
        elif args.install_schedule:
            install_schedules(selected, config, logger)
        elif args.uninstall_schedule:
            uninstall_schedules(selected, logger)
    except Exception as exc:
        logger.error("Error: %s", exc)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
