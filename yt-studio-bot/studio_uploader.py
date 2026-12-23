#!/usr/bin/env python3
"""
YouTube Studio Playwright Auto-Uploader (Multi-Channel, Zero API Quota).

Uses persistent Chrome profiles per channel so each channel stays logged in,
reads videos from each channel's local folder, processes in batches (default 15),
and deletes uploaded files locally after YouTube Studio confirms save/publish.
"""

import argparse
import fcntl
import json
import logging
import plistlib
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from live_preview import PreviewSession, build_chrome_args, build_context_kwargs, notify_macos, resolve_headless
from schedule_sync import auto_adjust_schedule_from_last_upload, normalize_slot_cursor
from shared_ledger import (
    is_uploaded_by,
    reconcile_shared_folder,
    record_shared_upload,
    record_viral_shared_upload,
)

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


@contextmanager
def _config_lock() -> Iterator[None]:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = LOG_DIR / ".channels.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def load_config() -> dict[str, Any]:
    """Load channels.json."""
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Config not found: {CONFIG_PATH}")
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_config(config: dict[str, Any]) -> None:
    """Persist channels.json safely with file locking and atomic replace."""
    with _config_lock():
        tmp_path = CONFIG_PATH.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
        tmp_path.replace(CONFIG_PATH)


def save_channel_config(channel_id: str, channel_cfg: dict[str, Any]) -> None:
    """Persist a single channel's config without clobbering concurrent channel updates."""
    with _config_lock():
        latest = load_config()
        latest.setdefault("channels", {})[channel_id] = channel_cfg
        tmp_path = CONFIG_PATH.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(latest, f, indent=2)
        tmp_path.replace(CONFIG_PATH)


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
    channel_cfg: dict[str, Any],
    extensions: set[str],
    channel_id: str | None = None,
    min_age_seconds: float = 0.0,
) -> list[Path]:
    """Return sorted list of video files in the channel's folder."""
    folder = Path(channel_cfg["video_folder"]).expanduser()
    folder.mkdir(parents=True, exist_ok=True)

    now = time.time()
    videos: list[Path] = []
    for p in folder.iterdir():
        if not (p.is_file() and p.suffix.lower() in extensions and not p.name.startswith(".")):
            continue
        if min_age_seconds > 0:
            try:
                st = p.stat()
                if st.st_size <= 0 or (now - st.st_mtime) < min_age_seconds:
                    continue
            except OSError:
                continue
        videos.append(p)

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
        args=build_chrome_args(headless),
        viewport={"width": 1280, "height": 860},
        **build_context_kwargs(headless),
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
    """Dismiss non-upload Studio promo/welcome overlays, browser warning interstitials, and Google survey popups."""
    try:
        skip_btn = page.get_by_text(re.compile(r"skip to youtube studio", re.I)).first
        if skip_btn.count() > 0 and skip_btn.is_visible():
            skip_btn.click(timeout=3000)
            page.wait_for_timeout(1500)
    except Exception:
        pass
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
        _raise_if_daily_limit(page)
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
        "ytcp-uploads-dialog tp-yt-paper-toast, "
        "tp-yt-paper-dialog .error-short, "
        "tp-yt-paper-dialog #error-message"
    )
    matches = page.locator(error_selector)
    for idx in range(min(matches.count(), 20)):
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


def _raise_if_daily_limit(page) -> None:
    """Raise DailyUploadLimitError immediately if Studio shows a daily upload limit banner."""
    limit_msg = _detect_daily_limit_error(page)
    if limit_msg:
        raise DailyUploadLimitError(limit_msg)


def _goto_studio_home(page, studio_home_url: str = "https://studio.youtube.com") -> str:
    """Navigate to YouTube Studio and wait for any /channel/ redirect to settle."""
    page.goto(studio_home_url, wait_until="domcontentloaded", timeout=60000)
    deadline = time.time() + 15
    while time.time() < deadline:
        if any(host in page.url for host in ("accounts.google.com", "accounts.youtube.com")):
            return page.url
        if "/channel/" in page.url and "/video/" not in page.url:
            return page.url
        time.sleep(0.25)
    return page.url


def _open_upload_dialog(page, channel_id: str) -> None:
    """Wait for YouTube Studio to load and open the video upload dialog."""
    entry_locator = page.locator(
        "ytcp-button.ytcpAppHeaderCreateIcon, "
        "#create-icon, "
        "ytcp-button#create-icon, "
        "ytcp-icon-button#upload-icon"
    ).first

    deadline = time.time() + 45
    last_dismiss = 0.0
    while time.time() < deadline:
        if any(host in page.url for host in ("accounts.google.com", "accounts.youtube.com")):
            raise RuntimeError(
                f"Channel '{channel_id}' is not signed in. Click 'Sign In Chrome' or run: "
                f"python3 studio_uploader.py --login --channel {channel_id}"
            )
        if entry_locator.count() > 0 and entry_locator.is_visible():
            break
        if time.time() - last_dismiss > 1.5:
            _dismiss_blocking_dialogs(page)
            last_dismiss = time.time()
        time.sleep(0.5)
    else:
        entry_locator.wait_for(state="visible", timeout=5000)

    _dismiss_blocking_dialogs(page)
    time.sleep(0.5)

    create_btn = page.locator(
        "ytcp-button.ytcpAppHeaderCreateIcon, "
        "#create-icon, "
        "ytcp-button#create-icon, "
        "button[aria-label='Create']"
    ).first
    upload_icon = page.locator("ytcp-icon-button#upload-icon").first

    if create_btn.count() > 0 and create_btn.is_visible():
        _safe_click(page, create_btn)
        upload_menu_item = page.locator(
            'tp-yt-paper-item[test-id="upload"], tp-yt-paper-item#text-item-0'
        ).first
        upload_menu_item.wait_for(state="visible", timeout=15000)
        upload_menu_item.click()
        time.sleep(0.5)
    else:
        upload_icon.wait_for(state="visible", timeout=15000)
        upload_icon.click()
        time.sleep(0.5)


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

    time.sleep(1.0)
    deadline = time.time() + 90
    confirmed_saved = False

    while time.time() < deadline:
        precheck_btn = _first_visible(page, precheck_btn_selector)
        if precheck_btn is not None:
            logger.info("[%s] Confirming content check prompt...", channel_id)
            time.sleep(0.5)
            precheck_btn.click()
            time.sleep(1.5)
            continue

        close_btn = _first_visible(page, close_selector)
        if close_btn is not None:
            time.sleep(0.5)
            close_btn.click()
            confirmed_saved = True
            time.sleep(1.0)
            break

        if not _is_dialog_open(page, open_dialog_selector):
            confirmed_saved = True
            break

        _raise_if_daily_limit(page)
        time.sleep(0.5)

    # Wait for the upload dialog to disappear completely before continuing
    close_wait_deadline = time.time() + 20
    while time.time() < close_wait_deadline:
        if not _is_dialog_open(page, open_dialog_selector):
            break
        # Handle any follow-up close button if one appeared after pre-check confirm
        close_btn = _first_visible(page, close_selector)
        if close_btn is not None:
            time.sleep(0.5)
            close_btn.click()
            confirmed_saved = True
            time.sleep(1.0)
            continue
        time.sleep(0.4)

    if not confirmed_saved or _is_dialog_open(page, "ytcp-uploads-dialog tp-yt-paper-dialog#dialog"):
        raise RuntimeError(
            f"Upload dialog did not finish saving/closing for '{video_name}'; keeping local file."
        )

    # Brief settle time before starting the next upload
    time.sleep(2.0)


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

    _raise_if_daily_limit(page)
    date_trigger.wait_for(state="visible", timeout=15000)
    date_trigger.scroll_into_view_if_needed()
    trigger_sample = (date_trigger.inner_text() or "").strip()
    _safe_click(page, date_trigger)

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
    _safe_click(page, time_input)
    page.keyboard.press("Meta+A")
    page.keyboard.press("Backspace")
    time_input.fill(time_str)
    page.keyboard.press("Enter")
    time.sleep(0.5)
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
    studio_home_url: str = "https://studio.youtube.com",
    preview: Any = None,
) -> str:
    """Drive YouTube Studio UI to upload and save one video. Returns settled Studio channel URL."""
    # Avoid reloading Studio between videos if already on channel dashboard with no open dialog
    if (
        "studio.youtube.com" not in page.url
        or "/channel/" not in page.url
        or "/video/" in page.url
        or _is_dialog_open(page, "ytcp-uploads-dialog tp-yt-paper-dialog#dialog")
    ):
        studio_home_url = _goto_studio_home(page, studio_home_url)
    elif "/channel/" in page.url and "/video/" not in page.url:
        studio_home_url = page.url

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
        _raise_if_daily_limit(page)
        if title_box.count() > 0 and title_box.is_visible():
            break
        if preview is not None:
            preview.capture(page)
        time.sleep(0.4)
    else:
        title_box.wait_for(state="visible", timeout=5000)
    if preview is not None:
        preview.capture(page, force=True)

    # Wait briefly for upload dialog scrim/overlay to settle, checking for daily limit banner
    scrim = page.locator("ytcp-uploads-dialog .dialog-scrim").first
    scrim_deadline = time.time() + 10
    while time.time() < scrim_deadline:
        _raise_if_daily_limit(page)
        try:
            if scrim.count() == 0 or not scrim.is_visible():
                break
        except Exception:
            break
        time.sleep(0.4)
    _raise_if_daily_limit(page)
    time.sleep(0.5)

    safe_title = re.sub(r"[<>]", "", meta["title"]).replace("\n", " ").strip()[:100] or "Untitled Video"
    _safe_click(page, title_box)
    page.keyboard.press("Meta+A")
    page.keyboard.press("Backspace")
    title_box.fill(safe_title)
    time.sleep(0.4)

    if meta["description"]:
        desc_box = page.locator(
            "#description-textarea #textbox, ytcp-video-description #textbox, #description-textbox #textbox"
        ).first
        desc_box.wait_for(state="visible", timeout=15000)
        desc_box.scroll_into_view_if_needed()
        _safe_click(page, desc_box)
        page.keyboard.press("Meta+A")
        page.keyboard.press("Backspace")
        desc_box.fill(meta["description"])
        time.sleep(0.4)

    if thumbnail:
        thumb_input = page.locator(
            'ytcp-thumbnail-uploader input#file-loader[type="file"], input#file-loader[type="file"]'
        ).first
        if thumb_input.count() > 0 and thumb_input.is_enabled():
            thumb_input.set_input_files(str(thumbnail))
            logger.info("[%s] Attached thumbnail: %s", channel_id, thumbnail.name)
            time.sleep(0.5)

    # Made for kids selection
    kids_name = "VIDEO_MADE_FOR_KIDS_MFK" if meta["made_for_kids"] else "VIDEO_MADE_FOR_KIDS_NOT_MFK"
    kids_radio = page.locator(f'tp-yt-paper-radio-button[name="{kids_name}"]').first
    kids_radio.wait_for(state="visible", timeout=15000)
    kids_radio.scroll_into_view_if_needed()
    _safe_click(page, kids_radio)
    time.sleep(0.4)
    if preview is not None:
        preview.capture(page, force=True)

    # Step through Next -> Video elements -> Checks -> Visibility
    done_btn = page.locator("#done-button").first
    next_btn = page.locator("#next-button").first
    for _ in range(4):
        if done_btn.count() > 0 and done_btn.is_visible():
            break
        _raise_if_daily_limit(page)
        next_btn.wait_for(state="visible", timeout=20000)
        _wait_until_enabled(next_btn, timeout_sec=10.0)
        _raise_if_daily_limit(page)
        _safe_click(page, next_btn)
        time.sleep(0.8)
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
                time.sleep(0.5)
        vis_radio.wait_for(state="visible", timeout=20000)
        vis_radio.scroll_into_view_if_needed()
        _safe_click(page, vis_radio)
        time.sleep(0.5)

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
        _raise_if_daily_limit(page)
        time.sleep(2)

    if done_btn.get_attribute("disabled") is not None or done_btn.get_attribute("aria-disabled") == "true":
        _raise_if_daily_limit(page)
        raise RuntimeError(
            f"YouTube Studio did not enable the Save/Schedule button for '{video_path.name}' "
            "(check date/time or upload status)."
        )

    time.sleep(0.5)
    _safe_click(page, done_btn)
    _confirm_and_close_upload(page, channel_id, video_path.name, logger)
    logger.info("[%s] Saved '%s' (%s)", channel_id, safe_title, meta["visibility"])
    return studio_home_url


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

    next_day = max(last_date + timedelta(days=1), datetime.now().date())
    new_start_date = next_day.strftime("%Y-%m-%d")
    channel_cfg["publish_start_date"] = new_start_date
    channel_cfg["schedule_slot_index"] = 0
    auto_adjust_schedule_from_last_upload(
        channel_cfg,
        LOG_DIR / f"{channel_id}_uploaded.json",
        min_lead_minutes=15,
        last_scheduled_dt=last_scheduled_dt,
    )
    save_channel_config(channel_id, channel_cfg)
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

    if not dry_run and str(channel_cfg.get("after_upload", "")).lower() == "shared_delete":
        rec = reconcile_shared_folder(channel_cfg["video_folder"])
        if rec["deleted_files"]:
            logger.info("[%s] Reconciled shared folder: deleted %d ineligible/completed file(s).", channel_id, rec["deleted_files"])

    pending = get_pending_videos(channel_cfg, extensions, channel_id=channel_id, min_age_seconds=8.0)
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

    slot_adj = auto_adjust_schedule_from_last_upload(
        channel_cfg,
        LOG_DIR / f"{channel_id}_uploaded.json",
        min_lead_minutes=15,
    )
    if slot_adj:
        save_channel_config(channel_id, channel_cfg)
        logger.info(
            "[%s] Auto-adjusted schedule from last upload to %s (slot #%d -> %s).",
            channel_id,
            slot_adj["publish_start_date"],
            slot_adj["schedule_slot_index"],
            slot_adj["next_publish_dt"].strftime("%Y-%m-%d %H:%M"),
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
    headless = resolve_headless(config, channel_cfg, default=True)
    preview = PreviewSession(
        bot="yt",
        profile_id=channel_id,
        label=str(channel_cfg.get("name", channel_id)),
        headless=headless,
    )

    with sync_playwright() as p:
        context = launch_profile_context(p, profile_dir, browser_channel, headless=headless)
        page = context.pages[0] if context.pages else context.new_page()
        preview.attach_page(page)
        preview.capture(page, status="running", message="YouTube Studio browser ready.", force=True)
        studio_home_url = "https://studio.youtube.com"
        last_scheduled_dt: datetime | None = None
        uploaded_count = 0
        hit_youtube_daily_limit = False
        try:
            for idx in range(0, len(target_videos), batch_size):
                batch = target_videos[idx : idx + batch_size]
                batch_num = (idx // batch_size) + 1
                logger.info("[%s] Starting batch %d/%d (%d videos)...", channel_id, batch_num, total_batches, len(batch))
                for vp in batch:
                    if uploaded_count > 0 and uploaded_count % 5 == 0:
                        try:
                            new_page = context.new_page()
                            page.close()
                            page = new_page
                            preview.attach_page(page)
                        except Exception:
                            pass
                    meta, thumb = resolve_metadata(vp, channel_cfg)
                    pub_dt = compute_publish_datetime(channel_cfg, slot_index)
                    preview.update(status="running", message=f"Uploading ({uploaded_count + 1}/{len(target_videos)}): {vp.name}")
                    try:
                        studio_home_url = upload_single_video(
                            page,
                            channel_id,
                            vp,
                            meta,
                            thumb,
                            logger,
                            publish_dt=pub_dt,
                            channel_cfg=channel_cfg,
                            studio_home_url=studio_home_url,
                            preview=preview,
                        )
                        uploaded_count += 1
                        preview.capture(page, status="running", message=f"Uploaded ({uploaded_count}/{len(target_videos)}): {vp.name}", force=True)
                        if pub_dt:
                            last_scheduled_dt = pub_dt
                            meta["visibility"] = f"schedule ({pub_dt.strftime('%Y-%m-%d %H:%M')})"
                            slot_index += 1
                            channel_cfg["schedule_slot_index"] = slot_index
                            if normalize_slot_cursor(channel_cfg, slot_index):
                                slot_index = int(channel_cfg["schedule_slot_index"])
                            save_channel_config(channel_id, channel_cfg)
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
                        slot_adj = auto_adjust_schedule_from_last_upload(
                            channel_cfg,
                            LOG_DIR / f"{channel_id}_uploaded.json",
                            min_lead_minutes=15,
                            last_scheduled_dt=last_scheduled_dt,
                        )
                        if slot_adj:
                            save_channel_config(channel_id, channel_cfg)
                            logger.info(
                                "[%s] Auto-adjusted schedule after publish error to %s (slot #%d -> %s).",
                                channel_id,
                                slot_adj["publish_start_date"],
                                slot_adj["schedule_slot_index"],
                                slot_adj["next_publish_dt"].strftime("%Y-%m-%d %H:%M"),
                            )
                        logger.error("[%s] Failed on %s: %s (screenshot: %s)", channel_id, vp.name, exc, shot)
                        is_auth = any(k in str(exc).lower() for k in ("sign in", "login", "verify", "captcha", "accounts.google"))
                        preview.finish(
                            status="needs_login" if is_auth else "error",
                            message=f"{'Login needed' if is_auth else 'Error'}: {str(exc)[:180]}",
                            page=page,
                        )
                        notify_macos(
                            f"YouTube: {channel_cfg.get('name', channel_id)}",
                            f"Login/verification needed on {vp.name}" if is_auth else f"Upload failed on {vp.name}: {str(exc)[:120]}",
                        )
                        raise
                if hit_youtube_daily_limit:
                    notify_macos(
                        f"YouTube: {channel_cfg.get('name', channel_id)}",
                        f"Daily upload limit reached after {uploaded_count} video(s).",
                    )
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
            preview.finish(status="done", message=f"Finished — {uploaded_count} video(s) uploaded.", page=page)
            if uploaded_count > 0:
                notify_macos(
                    f"YouTube: {channel_cfg.get('name', channel_id)}",
                    f"Done! {uploaded_count} video(s) uploaded.",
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


def _cleanup_viral_file(
    video_path: Path,
    thumbnail: Path | None,
    channel_cfg: dict[str, Any],
    logger: logging.Logger,
    channel_id: str,
    manifest_id: str,
    shared_targets: list[str],
) -> None:
    """Apply channel after_upload cleanup for a viral upload without relying on channel video_folder."""
    action = str(channel_cfg.get("after_upload", "delete")).lower()
    if action == "keep":
        return
    if action == "shared_delete" and len(shared_targets) > 1:
        ready, _, missing = record_viral_shared_upload(
            manifest_id, video_path, f"youtube:{channel_id}", shared_targets
        )
        if not ready:
            logger.info(
                "[%s] Viral clip '%s' kept on disk — waiting for: %s",
                channel_id,
                video_path.name,
                ", ".join(missing),
            )
            return
        files = [video_path]
        sidecar = video_path.with_suffix(".json")
        if sidecar.exists():
            files.append(sidecar)
        if thumbnail and thumbnail.exists():
            files.append(thumbnail)
        for f in files:
            f.unlink(missing_ok=True)
            logger.info("[%s] Deleted shared viral file (all platforms uploaded): %s", channel_id, f.name)
        return
    cfg_copy = dict(channel_cfg)
    if action == "shared_delete":
        cfg_copy["after_upload"] = "delete"
    cleanup_local_files(video_path, thumbnail, cfg_copy, logger, channel_id=channel_id)


def run_viral_manifest(
    channel_id: str,
    config: dict[str, Any],
    manifest_path: Path,
    logger: logging.Logger,
    dry_run: bool = False,
) -> None:
    """Upload a viral manifest batch without modifying publish_start_date or schedule_slot_index."""
    if not manifest_path.exists():
        raise FileNotFoundError(f"Viral manifest not found: {manifest_path}")
    with manifest_path.open("r", encoding="utf-8") as f:
        manifest = json.load(f)

    channel_cfg = config["channels"][channel_id]
    manifest_id = str(manifest.get("manifest_id") or manifest_path.stem)
    shared_targets = [str(t) for t in manifest.get("targets", []) if str(t).strip()]
    items = [item for item in manifest.get("items", []) if Path(str(item.get("path", ""))).exists()]
    if not items:
        logger.info("[%s] Viral manifest has no existing video files: %s", channel_id, manifest_path)
        return

    logger.info(
        "[%s] Starting VIRAL upload for %d clip(s) (2027 schedule untouched)%s.",
        channel_id,
        len(items),
        " [DRY RUN]" if dry_run else "",
    )

    if dry_run:
        for idx, item in enumerate(items, start=1):
            vp = Path(str(item["path"]))
            meta, thumb = resolve_metadata(vp, channel_cfg)
            mode = str(item.get("mode", "publish_now")).lower()
            pub_str = str(item.get("publish_at") or "").strip()
            if mode == "schedule" and pub_str:
                meta["visibility"] = "schedule"
                sched_info = f" -> Schedule: {pub_str}"
            else:
                meta["visibility"] = "public"
                sched_info = " -> Publish Now (public)"
            logger.info("  %d. %s | Title: '%s'%s", idx, vp.name, meta["title"], sched_info)
        return

    from playwright.sync_api import sync_playwright

    profile_dir = Path(channel_cfg["profile_dir"]).expanduser()
    browser_channel = config.get("browser_channel", "chrome")
    headless = resolve_headless(config, channel_cfg, default=True)
    preview = PreviewSession(
        bot="yt",
        profile_id=channel_id,
        label=str(channel_cfg.get("name", channel_id)),
        headless=headless,
    )

    with sync_playwright() as p:
        context = launch_profile_context(p, profile_dir, browser_channel, headless=headless)
        page = context.pages[0] if context.pages else context.new_page()
        preview.attach_page(page)
        preview.capture(page, status="running", message="YouTube viral uploader ready.", force=True)
        studio_home_url = "https://studio.youtube.com"
        try:
            for idx, item in enumerate(items):
                if idx > 0 and idx % 5 == 0:
                    try:
                        new_page = context.new_page()
                        page.close()
                        page = new_page
                        preview.attach_page(page)
                    except Exception:
                        pass
                vp = Path(str(item["path"]))
                preview.update(status="running", message=f"Viral upload ({idx + 1}/{len(items)}): {vp.name}")
                meta, thumb = resolve_metadata(vp, channel_cfg)
                mode = str(item.get("mode", "publish_now")).lower()
                pub_str = str(item.get("publish_at") or "").strip()
                pub_dt: datetime | None = None
                if mode == "schedule" and pub_str:
                    pub_dt = datetime.strptime(pub_str, "%Y-%m-%d %H:%M")
                    meta["visibility"] = "schedule"
                else:
                    meta["visibility"] = "public"

                try:
                    studio_home_url = upload_single_video(
                        page,
                        channel_id,
                        vp,
                        meta,
                        thumb,
                        logger,
                        publish_dt=pub_dt,
                        channel_cfg=channel_cfg,
                        studio_home_url=studio_home_url,
                        preview=preview,
                    )
                    log_meta = dict(meta)
                    log_meta["visibility"] = (
                        f"viral ({pub_dt.strftime('%Y-%m-%d %H:%M')})" if pub_dt else "public (viral)"
                    )
                    record_upload(channel_id, vp, log_meta)
                    _cleanup_viral_file(
                        vp, thumb, channel_cfg, logger, channel_id, manifest_id, shared_targets
                    )
                except Exception as exc:
                    shot = LOG_DIR / f"error_{channel_id}_viral_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                    try:
                        page.screenshot(path=str(shot))
                    except Exception:
                        shot = None
                    logger.error("[%s] Viral upload failed on %s: %s (screenshot: %s)", channel_id, vp.name, exc, shot)
                    preview.finish(status="error", message=f"Viral error: {str(exc)[:180]}", page=page)
                    notify_macos(f"YouTube: {channel_cfg.get('name', channel_id)}", f"Viral upload failed: {vp.name}")
                    raise
            preview.finish(status="done", message=f"Finished — {len(items)} viral upload(s) done.", page=page)
            notify_macos(f"YouTube: {channel_cfg.get('name', channel_id)}", f"Done! {len(items)} viral video(s) uploaded.")
        finally:
            context.close()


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
    parser.add_argument("--video-folder", "--path", dest="video_folder", help="Override target video folder path for this run")
    parser.add_argument("--viral-manifest", dest="viral_manifest", help="Path to a viral upload manifest JSON")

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

        if args.video_folder:
            override_folder = str(Path(args.video_folder).expanduser())
            for cid in selected:
                config["channels"][cid]["video_folder"] = override_folder

        if args.login:
            if len(selected) != 1:
                raise ValueError("Use --login with a single --channel <id> at a time.")
            login_channel(selected[0], config, logger)
        elif args.dry_run:
            for cid in selected:
                if args.viral_manifest:
                    run_viral_manifest(cid, config, Path(args.viral_manifest).expanduser(), logger, dry_run=True)
                else:
                    run_channel(cid, config, logger, dry_run=True)
        elif args.run_now:
            for cid in selected:
                if args.viral_manifest:
                    run_viral_manifest(cid, config, Path(args.viral_manifest).expanduser(), logger, dry_run=False)
                else:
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
