#!/usr/bin/env python3
"""
Meta Business Suite Playwright Reel Auto-Uploader & Rolling Scheduler.

Supports multiple persistent Chrome profiles (one per Meta/Instagram account),
daily time slots (e.g. 4, 5, 6, or 10 Reels/day), a 28-day rolling buffer
(within Meta Business Suite's ~29-day scheduling cap), macOS launchd daily
auto-replenish, and shared-folder multi-platform delete coordination.
"""

from __future__ import annotations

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
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from image_to_reel import convert_images_in_folder, get_pending_images
from shared_ledger import is_uploaded_by, record_shared_upload

BASE_DIR = Path(__file__).resolve().parent
META_CONFIG_PATH = BASE_DIR / "meta_accounts.json"
LOG_DIR = BASE_DIR / "logs"

LAUNCHD_PREFIX = "com.metareelsbot"
THUMBNAIL_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
DEFAULT_META_URL = "https://business.facebook.com/latest/"
DEFAULT_MAX_REEL_SIZE_MB = 100

META_LIMIT_PATTERNS = (
    "daily limit",
    "upload limit",
    "too many",
    "rate limit",
    "cannot schedule",
    "can't schedule",
    "schedule up to",
    "29 days",
    "30 days",
    "maximum number",
    "try again later",
)


class MetaBufferFullError(RuntimeError):
    """Raised when the rolling schedule buffer or Meta's schedule limit is reached."""


def setup_logging() -> logging.Logger:
    """Configure shared file and console logging."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("meta_reels_bot")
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


def load_meta_config() -> dict[str, Any]:
    """Load meta_accounts.json."""
    if not META_CONFIG_PATH.exists():
        raise FileNotFoundError(f"Meta config not found: {META_CONFIG_PATH}")
    with META_CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_meta_config(config: dict[str, Any]) -> None:
    """Persist meta_accounts.json."""
    with META_CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)


def compute_publish_datetime(account_cfg: dict[str, Any], slot_index: int) -> datetime | None:
    """Compute scheduled publish datetime for a given slot index."""
    if str(account_cfg.get("visibility", "schedule")).lower() != "schedule":
        return None
    start_str = str(account_cfg.get("publish_start_date", "")).strip()
    slots = [str(s).strip() for s in account_cfg.get("publish_slots", []) if str(s).strip()]
    if not start_str or not slots:
        raise ValueError(
            "Schedule mode requires 'publish_start_date' (YYYY-MM-DD) and 'publish_slots' (e.g. ['10:00', '13:00'])."
        )

    start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
    day_offset = slot_index // len(slots)
    time_str = slots[slot_index % len(slots)]
    hour, minute = map(int, time_str.split(":"))
    target_date = start_date + timedelta(days=day_offset)
    return datetime(target_date.year, target_date.month, target_date.day, hour, minute)


def resolve_next_valid_slot(
    account_cfg: dict[str, Any],
    start_slot_index: int,
    min_lead_minutes: int = 25,
) -> tuple[datetime | None, int]:
    """Advance past expired slots so Meta Business Suite only receives valid future timestamps."""
    if str(account_cfg.get("visibility", "schedule")).lower() != "schedule":
        return None, start_slot_index
    min_dt = datetime.now() + timedelta(minutes=min_lead_minutes)
    idx = max(0, int(start_slot_index))
    for _ in range(5000):
        dt = compute_publish_datetime(account_cfg, idx)
        if dt is None or dt >= min_dt:
            return dt, idx
        idx += 1
    raise ValueError("Could not find a valid future publish slot.")


def compute_buffer_status(account_cfg: dict[str, Any]) -> dict[str, Any]:
    """Calculate rolling schedule buffer status (days queued ahead, capacity, full state)."""
    slots = [str(s).strip() for s in account_cfg.get("publish_slots", []) if str(s).strip()]
    max_days = max(1, int(account_cfg.get("max_days_ahead", 28)))
    visibility = str(account_cfg.get("visibility", "schedule")).lower()
    if visibility != "schedule" or not slots:
        return {
            "enabled": False,
            "max_days_ahead": max_days,
            "reels_per_day": len(slots),
            "days_queued": 0,
            "slots_remaining": 0,
            "buffer_full": False,
            "next_slot_preview": "Publish immediately" if visibility != "schedule" else "No slots set",
            "queued_through": "",
        }

    try:
        next_dt, next_idx = resolve_next_valid_slot(account_cfg, int(account_cfg.get("schedule_slot_index", 0)))
    except Exception:
        return {
            "enabled": True,
            "max_days_ahead": max_days,
            "reels_per_day": len(slots),
            "days_queued": 0,
            "slots_remaining": 0,
            "buffer_full": False,
            "next_slot_preview": "Invalid date/slots",
            "queued_through": "",
        }

    assert next_dt is not None
    horizon_dt = datetime.now() + timedelta(days=max_days)
    remaining_slots = 0
    probe_idx = next_idx
    last_queued_dt: datetime | None = None
    if next_idx > 0:
        try:
            last_queued_dt = compute_publish_datetime(account_cfg, next_idx - 1)
        except Exception:
            last_queued_dt = None

    while True:
        probe_dt = compute_publish_datetime(account_cfg, probe_idx)
        if probe_dt is None or probe_dt > horizon_dt:
            break
        remaining_slots += 1
        probe_idx += 1
        if remaining_slots > 2000:
            break

    today = datetime.now().date()
    days_queued = max(0, (next_dt.date() - today).days)
    buffer_full = next_dt > horizon_dt
    queued_through = (
        last_queued_dt.strftime("%Y-%m-%d %I:%M %p")
        if last_queued_dt
        else next_dt.strftime("%Y-%m-%d")
    )

    return {
        "enabled": True,
        "max_days_ahead": max_days,
        "reels_per_day": len(slots),
        "days_queued": min(days_queued, max_days),
        "slots_remaining": remaining_slots,
        "buffer_full": buffer_full,
        "next_slot_index": next_idx,
        "next_slot_preview": next_dt.strftime("%Y-%m-%d %I:%M %p"),
        "queued_through": queued_through,
    }


def clean_title_from_filename(filename: str) -> str:
    """Convert filename into a clean hook/title."""
    stem = Path(filename).stem
    cleaned = re.sub(r"[_\-]+", " ", stem).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned.title() if cleaned else "Untitled Reel")[:120]


def _probe_video_dimensions(video_path: Path) -> tuple[int, int] | None:
    """Return (width, height) of the primary video stream using ffprobe, or None on failure."""
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            return None
        data = json.loads(res.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return None
        width = int(streams[0].get("width") or 0)
        height = int(streams[0].get("height") or 0)
        if width > 0 and height > 0:
            return width, height
    except Exception:
        return None
    return None


def is_valid_reel_video(
    video_path: Path,
    max_size_mb: float = DEFAULT_MAX_REEL_SIZE_MB,
    logger: logging.Logger | None = None,
) -> bool:
    """Return True only if video_path is a vertical 9:16-like Reel within the file size limit."""
    size_mb = video_path.stat().st_size / (1024 * 1024)
    if size_mb > max_size_mb:
        if logger:
            logger.info(
                "Skipping %s: file size %.1f MB exceeds %.0f MB limit",
                video_path.name,
                size_mb,
                max_size_mb,
            )
        return False

    dims = _probe_video_dimensions(video_path)
    if dims is None:
        if logger:
            logger.warning("Skipping %s: could not probe video dimensions", video_path.name)
        return False

    width, height = dims
    ratio = width / height
    if height <= width or not (0.45 <= ratio <= 0.65):
        if logger:
            logger.info(
                "Skipping %s: %dx%d (ratio %.2f) is not a 9:16 vertical Reel",
                video_path.name,
                width,
                height,
                ratio,
            )
        return False

    return True


def get_pending_videos(
    account_cfg: dict[str, Any], extensions: set[str], account_id: str | None = None
) -> list[Path]:
    """Return sorted list of valid 9:16 Reel video files pending upload for this Meta account."""
    folder = Path(account_cfg["video_folder"]).expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("meta_reels_bot") if account_id else None
    max_size_mb = float(account_cfg.get("max_file_size_mb", DEFAULT_MAX_REEL_SIZE_MB))

    videos = [
        p
        for p in folder.iterdir()
        if p.is_file()
        and p.suffix.lower() in extensions
        and not p.name.startswith(".")
        and is_valid_reel_video(p, max_size_mb=max_size_mb, logger=log)
    ]

    if account_id and str(account_cfg.get("after_upload", "shared_delete")).lower() == "shared_delete":
        profile_key = f"instagram:{account_id}"
        videos = [p for p in videos if not is_uploaded_by(folder, p, profile_key)]

    sort_order = account_cfg.get("sort_order", "oldest_first")
    if sort_order == "newest_first":
        videos.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    elif sort_order == "alphabetical":
        videos.sort(key=lambda p: p.name.lower())
    else:
        videos.sort(key=lambda p: p.stat().st_mtime)
    return videos


def get_thumbnails_in_folder(folder_path: str | Path | None) -> list[Path]:
    """Return sorted cover/thumbnail image files in a folder."""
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


def resolve_reel_metadata(video_path: Path, account_cfg: dict[str, Any]) -> tuple[dict[str, Any], Path | None]:
    """Build Reel caption from filename title + default caption/hashtags (or .json sidecar)."""
    sidecar = video_path.with_suffix(".json")
    overrides: dict[str, Any] = {}
    if sidecar.exists():
        with sidecar.open("r", encoding="utf-8") as f:
            overrides = json.load(f)

    thumbnail: Path | None = None
    thumb_folder = str(account_cfg.get("thumbnail_folder") or "").strip()
    if thumb_folder:
        thumbs = get_thumbnails_in_folder(thumb_folder)
        if thumbs:
            matched = next((p for p in thumbs if p.stem == video_path.stem), None)
            thumbnail = matched or thumbs[0]
    else:
        for ext in THUMBNAIL_EXTENSIONS:
            candidate = video_path.with_suffix(ext)
            if candidate.exists():
                thumbnail = candidate
                break

    title = str(overrides.get("title") or clean_title_from_filename(video_path.name)).strip()
    default_desc = str(
        overrides.get("description")
        if "description" in overrides
        else account_cfg.get("default_description", "")
    ).strip()

    if overrides.get("caption"):
        caption = str(overrides["caption"]).strip()
    elif default_desc:
        caption = f"{title}\n\n{default_desc}"
    else:
        caption = title

    meta = {
        "title": title[:120],
        "caption": caption[:2200],
        "visibility": str(overrides.get("visibility") or account_cfg.get("visibility", "schedule")).lower(),
        "post_to": str(account_cfg.get("post_to", "instagram")).lower(),
        "share_to_feed": bool(account_cfg.get("share_to_feed", True)),
    }
    return meta, thumbnail


def record_upload(account_id: str, video_path: Path, meta: dict[str, Any]) -> None:
    """Append upload record to per-account JSON log."""
    log_path = LOG_DIR / f"meta_{account_id}_uploaded.json"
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
    account_cfg: dict[str, Any],
    logger: logging.Logger,
    account_id: str,
) -> None:
    """Delete, shared-delete, or move local video after Meta Business Suite confirms schedule."""
    action = str(account_cfg.get("after_upload", "shared_delete")).lower()
    if action == "keep":
        return

    files = [video_path]
    sidecar = video_path.with_suffix(".json")
    if sidecar.exists():
        files.append(sidecar)
    if thumbnail and thumbnail.exists():
        files.append(thumbnail)

    if action == "shared_delete":
        ready, _, missing = record_shared_upload(
            account_cfg["video_folder"], video_path, f"instagram:{account_id}"
        )
        if not ready:
            logger.info(
                "[meta:%s] Kept shared file '%s' on disk — waiting for: %s",
                account_id,
                video_path.name,
                ", ".join(missing),
            )
            return
        for f in files:
            f.unlink(missing_ok=True)
            logger.info("[meta:%s] Deleted shared file (all platforms uploaded): %s", account_id, f.name)
        return

    if action == "delete":
        for f in files:
            f.unlink(missing_ok=True)
            logger.info("[meta:%s] Deleted local file: %s", account_id, f.name)
    elif action == "move":
        dest_dir = Path(account_cfg.get("uploaded_folder", video_path.parent / "uploaded")).expanduser()
        dest_dir.mkdir(parents=True, exist_ok=True)
        for f in files:
            shutil.move(str(f), str(dest_dir / f.name))
            logger.info("[meta:%s] Moved local file: %s -> %s", account_id, f.name, dest_dir)


def launch_profile_context(playwright, profile_dir: Path, browser_channel: str, headless: bool):
    """Launch a persistent Chrome context for a specific Meta account profile."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir),
        channel=browser_channel,
        headless=headless,
        args=["--disable-blink-features=AutomationControlled"],
        viewport={"width": 1360, "height": 900},
    )


def build_reels_composer_url(base_url: str) -> str:
    """Build Meta Business Suite Reels composer URL preserving asset_id and business_id."""
    parsed = urlparse(base_url.strip() or DEFAULT_META_URL)
    qs = parse_qs(parsed.query)
    kept: dict[str, str] = {}
    for key in ("asset_id", "business_id"):
        if key in qs and qs[key]:
            kept[key] = qs[key][0]
    query_str = urlencode(kept)
    return urlunparse(("https", parsed.netloc or "business.facebook.com", "/latest/reels_composer", "", query_str, ""))


def login_account(account_id: str, config: dict[str, Any], logger: logging.Logger) -> None:
    """Open Chrome with the account's persistent profile so the user can sign into Meta Business Suite."""
    from playwright.sync_api import sync_playwright

    cfg = config["accounts"][account_id]
    profile_dir = Path(cfg["profile_dir"]).expanduser()
    browser_channel = config.get("browser_channel", "chrome")
    target_url = str(cfg.get("meta_business_url") or DEFAULT_META_URL).strip()

    logger.info("[meta:%s] Opening Chrome for '%s'...", account_id, cfg.get("name", account_id))
    with sync_playwright() as p:
        context = launch_profile_context(p, profile_dir, browser_channel, headless=False)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(target_url, wait_until="domcontentloaded")
        print(f"\n>>> Sign into Meta Business Suite for '{account_id}' in the opened Chrome window.")
        print(">>> Once your Business Suite home loads, press ENTER here in Terminal to save the session...")
        input()
        context.close()
    logger.info("[meta:%s] Saved browser session at %s", account_id, profile_dir)


def _first_visible(page, selectors: tuple[str, ...]):
    """Return the first currently visible locator among candidate selectors."""
    for sel in selectors:
        matches = page.locator(sel)
        count = min(matches.count(), 12)
        for idx in range(count):
            el = matches.nth(idx)
            try:
                if el.is_visible():
                    return el
            except Exception:
                continue
    return None


def _detect_meta_limit_error(page) -> str | None:
    """Return visible Meta Business Suite limit or error banner text if present."""
    candidates = page.locator("[role='alert'], [aria-live='assertive'], div:has-text('limit')")
    count = min(candidates.count(), 20)
    for idx in range(count):
        el = candidates.nth(idx)
        try:
            if not el.is_visible():
                continue
            text = (el.inner_text() or "").strip()
        except Exception:
            continue
        if len(text) > 300:
            continue
        lower = text.lower()
        if any(pat in lower for pat in META_LIMIT_PATTERNS):
            return text
    return None


def _open_reels_composer(page, account_id: str, account_cfg: dict[str, Any], logger: logging.Logger) -> None:
    """Navigate to Meta Business Suite Reels Composer and ensure user is logged in."""
    base_url = str(account_cfg.get("meta_business_url") or DEFAULT_META_URL).strip()
    composer_url = build_reels_composer_url(base_url)

    page.goto(composer_url, wait_until="domcontentloaded", timeout=60000)
    time.sleep(3.5)

    current = page.url.lower()
    if "login" in current or "checkpoint" in current:
        raise RuntimeError(
            f"Meta Business Suite is not signed in for '{account_id}'. Click 'Sign In Chrome' first."
        )

    # Check if composer loaded directly (Add Video button or file input present)
    add_video_selectors = (
        "[role='button']:has-text('Add Video')",
        "button:has-text('Add Video')",
        "[role='button']:has-text('Add video')",
        "button:has-text('Add video')",
    )
    if page.locator("input[type='file']").count() > 0 or _first_visible(page, add_video_selectors) is not None:
        logger.info("[meta:%s] Opened Meta Reels composer.", account_id)
        return

    # Fallback: open main Meta Business Suite page and click 'Create reel'
    page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
    time.sleep(3.5)
    if "login" in page.url.lower():
        raise RuntimeError(
            f"Meta Business Suite is not signed in for '{account_id}'. Click 'Sign In Chrome' first."
        )

    create_reel_btn = _first_visible(
        page,
        (
            "[role='button']:has-text('Create reel')",
            "button:has-text('Create reel')",
            "[role='button']:has-text('Create Reel')",
            "button:has-text('Create Reel')",
            "a:has-text('Create reel')",
        ),
    )
    if create_reel_btn is None:
        raise RuntimeError(
            "Could not find 'Create reel' on Meta Business Suite. Verify Meta Business URL and sign-in."
        )
    create_reel_btn.click()
    for _ in range(30):
        if page.locator("input[type='file']").count() > 0 or _first_visible(page, add_video_selectors) is not None:
            break
        time.sleep(1.0)
    else:
        raise RuntimeError("Timed out waiting for Meta Reels composer ('Add Video' or file input).")
    logger.info("[meta:%s] Opened Meta Reels composer.", account_id)


def _select_post_to_targets(page, post_to: str, logger: logging.Logger) -> None:
    """Select Facebook / Instagram destinations inside Meta Business Suite 'Post to' menu."""
    post_to = post_to.lower()
    if post_to not in ("instagram", "facebook", "both"):
        return

    # Look for the 'Post to' dropdown button in Reels composer
    post_to_btn = _first_visible(
        page,
        (
            "[aria-label*='Post to' i]",
            "div:has-text('Post to') + div [role='button']",
            "[role='combobox'][aria-label*='Post' i]",
            "[role='button']:has-text('Instagram')",
            "[role='button']:has-text('Facebook')",
        ),
    )
    if post_to_btn is None:
        logger.debug("Post-to dropdown not found; keeping Meta Business Suite default.")
        return

    try:
        post_to_btn.click(timeout=5000)
        time.sleep(1.0)
        checkboxes = page.locator("[role='menuitemcheckbox'], [role='checkbox']")
        for idx in range(min(checkboxes.count(), 12)):
            cb = checkboxes.nth(idx)
            if not cb.is_visible():
                continue
            label = (cb.inner_text() or cb.get_attribute("aria-label") or "").lower()
            checked = (cb.get_attribute("aria-checked") or "").lower() == "true"
            want_ig = post_to in ("instagram", "both")
            want_fb = post_to in ("facebook", "both")
            if "instagram" in label or "@" in label:
                if checked != want_ig:
                    cb.click()
                    time.sleep(0.4)
            elif "facebook" in label:
                if checked != want_fb:
                    cb.click()
                    time.sleep(0.4)
        page.keyboard.press("Escape")
        time.sleep(0.5)
    except Exception as exc:
        logger.warning("Could not adjust 'Post to' checkboxes cleanly (%s); continuing.", exc)


def _set_meta_schedule_datetime(page, publish_dt: datetime, logger: logging.Logger) -> None:
    """Select Schedule option in Meta Business Suite Share step and enter date + time."""
    sched_opt = _first_visible(
        page,
        (
            "[role='radio']:has-text('Schedule')",
            "div[role='button']:has-text('Schedule')",
            "button:has-text('Schedule')",
            "label:has-text('Schedule')",
        ),
    )
    if sched_opt is None:
        raise RuntimeError("Could not find 'Schedule' option on Meta Reels Share step.")
    sched_opt.click()
    time.sleep(1.2)

    date_str_slash = publish_dt.strftime("%d/%m/%Y")
    date_str_us = publish_dt.strftime("%m/%d/%Y")

    # Meta Business Suite renders date inputs as text inputs (e.g. placeholder dd/mm/yyyy or mm/dd/yyyy)
    date_inputs = page.locator("input[placeholder*='yyyy' i], input[aria-label*='Date' i]")
    if date_inputs.count() > 0:
        for idx in range(date_inputs.count()):
            inp = date_inputs.nth(idx)
            if not inp.is_visible():
                continue
            ph = (inp.get_attribute("placeholder") or "").lower()
            val = date_str_us if ph.startswith("mm") else date_str_slash
            inp.click(click_count=3)
            inp.fill(val)
            inp.press("Tab")
            time.sleep(0.4)

    # Meta time inputs are typically spinbuttons (hours, minutes, AM/PM) or HH:MM input
    hour_12 = publish_dt.strftime("%I").lstrip("0") or "12"
    minute_str = publish_dt.strftime("%M")
    ampm_str = publish_dt.strftime("%p")

    hour_inputs = page.locator("input[aria-label*='hour' i], input[aria-label*='Hours' i]")
    min_inputs = page.locator("input[aria-label*='minute' i], input[aria-label*='Minutes' i]")
    meridiem_inputs = page.locator("input[aria-label*='meridiem' i], input[aria-label*='AM/PM' i]")

    if hour_inputs.count() > 0 and min_inputs.count() > 0:
        for idx in range(hour_inputs.count()):
            h_el = hour_inputs.nth(idx)
            if not h_el.is_visible():
                continue
            h_el.click(click_count=3)
            h_el.fill(hour_12)
        for idx in range(min_inputs.count()):
            m_el = min_inputs.nth(idx)
            if not m_el.is_visible():
                continue
            m_el.click(click_count=3)
            m_el.fill(minute_str)
        for idx in range(meridiem_inputs.count()):
            a_el = meridiem_inputs.nth(idx)
            if not a_el.is_visible():
                continue
            a_el.click(click_count=3)
            a_el.fill(ampm_str)
    else:
        time_input = _first_visible(page, ("input[type='time']", "input[aria-label*='Time' i]"))
        if time_input is not None:
            time_input.fill(publish_dt.strftime("%H:%M"))

    time.sleep(0.8)
    logger.info("Set Meta Reel schedule datetime to %s", publish_dt.strftime("%Y-%m-%d %I:%M %p"))


def upload_single_reel(
    page,
    account_id: str,
    video_path: Path,
    meta: dict[str, Any],
    thumbnail: Path | None,
    logger: logging.Logger,
    publish_dt: datetime | None,
    account_cfg: dict[str, Any],
) -> None:
    """Upload and schedule one Reel via Meta Business Suite."""
    logger.info("[meta:%s] Uploading Reel: %s", account_id, video_path.name)
    _open_reels_composer(page, account_id, account_cfg, logger)
    _select_post_to_targets(page, meta["post_to"], logger)

    # Upload video file
    if page.locator("input[type='file']").count() > 0:
        page.locator("input[type='file']").first.set_input_files(str(video_path))
    else:
        add_video_btn = _first_visible(
            page,
            (
                "[role='button']:has-text('Add Video')",
                "button:has-text('Add Video')",
                "[role='button']:has-text('Add video')",
                "button:has-text('Add video')",
            ),
        )
        if add_video_btn is None:
            raise RuntimeError("Could not find 'Add Video' button or file input in Meta Reels composer.")
        with page.expect_file_chooser(timeout=15000) as fc_info:
            add_video_btn.click()
        fc_info.value.set_files(str(video_path))
    time.sleep(2.5)

    limit_msg = _detect_meta_limit_error(page)
    if limit_msg:
        raise MetaBufferFullError(limit_msg)

    # Fill Caption / Description
    caption_box = _first_visible(
        page,
        (
            "[role='textbox'][contenteditable='true']",
            "textarea[placeholder*='Describe' i]",
            "[aria-label*='Describe your reel' i]",
            "[aria-label*='caption' i]",
        ),
    )
    if caption_box is not None:
        caption_box.click()
        time.sleep(0.3)
        page.keyboard.press("Meta+A")
        page.keyboard.insert_text(meta["caption"])
        time.sleep(0.5)

    # Optional cover image
    if thumbnail and thumbnail.exists():
        img_inputs = page.locator("input[type='file'][accept*='image']")
        if img_inputs.count() > 0:
            try:
                img_inputs.first.set_input_files(str(thumbnail))
                time.sleep(1.5)
            except Exception as exc:
                logger.warning("[meta:%s] Could not attach cover image %s: %s", account_id, thumbnail.name, exc)

    # Advance through Meta Reels steps ("Next" until "Schedule" / "Share" step)
    for step_idx in range(10):
        sched_visible = _first_visible(
            page,
            (
                "[role='radio']:has-text('Schedule')",
                "div[role='button']:has-text('Schedule')",
                "button:has-text('Schedule')",
                "button:has-text('Share now')",
                "[role='button']:has-text('Share now')",
            ),
        )
        if sched_visible is not None:
            logger.info("[meta:%s] Reached Share/Schedule step.", account_id)
            break
        next_btn = _first_visible(
            page,
            (
                "div[role='button']:text-is('Next')",
                "button:text-is('Next')",
                "[role='button']:text-is('Next')",
            ),
        )
        if next_btn is None:
            exact_btn = page.get_by_role("button", name="Next", exact=True)
            if exact_btn.count() > 0 and exact_btn.last.is_visible():
                next_btn = exact_btn.last
        if next_btn is None:
            logger.info("[meta:%s] No 'Next' button visible (step %d); moving to Share/Schedule.", account_id, step_idx)
            break
        # Wait if Next is disabled while video uploads/processes
        for wait_idx in range(180):
            try:
                state = next_btn.evaluate(
                    """el => {
                        const st = getComputedStyle(el);
                        return {
                            disabled: Boolean(el.disabled),
                            ariaDisabled: el.getAttribute('aria-disabled'),
                            ancestorAriaDisabled: Boolean(el.closest('[aria-disabled="true"]')),
                            pointerEvents: st.pointerEvents,
                            cursor: st.cursor,
                            opacity: parseFloat(st.opacity || '1'),
                            bg: st.backgroundColor,
                        };
                    }"""
                )
                is_enabled = (
                    not state["disabled"]
                    and state["ariaDisabled"] != "true"
                    and not state["ancestorAriaDisabled"]
                    and state["pointerEvents"] != "none"
                    and state["cursor"] != "not-allowed"
                )
            except Exception as exc:
                state = {"error": str(exc)}
                is_enabled = False
            if wait_idx % 10 == 0:
                logger.info("[meta:%s] Next btn state (step %d, wait %d): %s", account_id, step_idx, wait_idx, state)
            if wait_idx == 15:
                dbg_shot = LOG_DIR / f"debug_meta_{account_id}_step{step_idx}.png"
                try:
                    page.screenshot(path=str(dbg_shot))
                    logger.info("[meta:%s] Saved debug screenshot: %s", account_id, dbg_shot)
                except Exception:
                    pass
            if is_enabled:
                break
            limit_msg = _detect_meta_limit_error(page)
            if limit_msg:
                raise MetaBufferFullError(limit_msg)
            time.sleep(2)
        logger.info("[meta:%s] Clicking 'Next' (step %d)...", account_id, step_idx)
        next_btn.click()
        time.sleep(2.5)

    # Set Schedule datetime or Share now
    if meta["visibility"] == "schedule" and publish_dt is not None:
        _set_meta_schedule_datetime(page, publish_dt, logger)
        submit_selectors = (
            "[role='button']:has-text('Schedule'):not([aria-disabled='true'])",
            "button:has-text('Schedule'):not(:disabled)",
        )
    else:
        submit_selectors = (
            "[role='button']:has-text('Share'):not([aria-disabled='true'])",
            "button:has-text('Share'):not(:disabled)",
        )

    # Wait for upload completion and click final Schedule / Share button
    deadline = time.time() + 1200
    final_btn = None
    while time.time() < deadline:
        limit_msg = _detect_meta_limit_error(page)
        if limit_msg:
            raise MetaBufferFullError(limit_msg)
        candidate = _first_visible(page, submit_selectors)
        if candidate is not None:
            # Make sure it's the footer primary CTA (usually the last visible matching Schedule/Share button)
            all_btns = page.locator(
                "[role='button']:has-text('Schedule'), button:has-text('Schedule')"
                if meta["visibility"] == "schedule"
                else "[role='button']:has-text('Share'), button:has-text('Share')"
            )
            if all_btns.count() > 0:
                last_btn = all_btns.nth(all_btns.count() - 1)
                aria_dis = (last_btn.get_attribute("aria-disabled") or "").lower()
                if last_btn.is_visible() and last_btn.get_attribute("disabled") is None and aria_dis != "true":
                    final_btn = last_btn
                    break
        time.sleep(2.5)

    if final_btn is None:
        raise RuntimeError(f"Meta Business Suite did not enable final Schedule/Share button for '{video_path.name}'.")

    final_btn.click()
    time.sleep(4.0)
    limit_msg = _detect_meta_limit_error(page)
    if limit_msg:
        raise MetaBufferFullError(limit_msg)

    # Wait for composer URL to leave reels_composer or show confirmation
    confirm_deadline = time.time() + 90
    while time.time() < confirm_deadline:
        if "reels_composer" not in page.url.lower():
            break
        toast_or_done = _first_visible(
            page,
            (
                "text=/Your reel has been scheduled/i",
                "text=/Reel scheduled/i",
                "text=/Your reel is being processed/i",
                "button:has-text('Done')",
            ),
        )
        if toast_or_done is not None:
            break
        time.sleep(2.0)

    logger.info("[meta:%s] Scheduled Reel '%s'", account_id, meta["title"])


def run_account(account_id: str, config: dict[str, Any], logger: logging.Logger, dry_run: bool = False) -> None:
    """Process Reels for one Meta/Instagram account up to quantity_per_run or buffer cap."""
    cfg = config["accounts"][account_id]
    extensions = {e.lower() for e in config.get("supported_extensions", [".mp4", ".mov"])}
    batch_size = int(config.get("batch_size", 10))
    quantity = int(cfg.get("quantity_per_run", 50))
    max_days_ahead = max(1, int(cfg.get("max_days_ahead", 28)))
    horizon_dt = datetime.now() + timedelta(days=max_days_ahead)

    watch_folder = str(cfg.get("image_watch_folder") or "").strip()
    if watch_folder:
        pending_imgs = get_pending_images(watch_folder)
        if pending_imgs:
            reel_dur = float(cfg.get("reel_duration_seconds", 8))
            if dry_run:
                logger.info(
                    "[meta:%s] Found %d Canva image(s) in watch folder '%s' (would convert to %.0fs Reels and delete sources).",
                    account_id,
                    len(pending_imgs),
                    watch_folder,
                    reel_dur,
                )
            else:
                conv_res = convert_images_in_folder(
                    watch_folder,
                    cfg["video_folder"],
                    duration_seconds=reel_dur,
                    delete_source=bool(cfg.get("delete_source_images", True)),
                    logger=logger,
                )
                logger.info(
                    "[meta:%s] Auto-converted %d Canva image(s) into Reels MP4s.",
                    account_id,
                    conv_res["converted_count"],
                )

    pending = get_pending_videos(cfg, extensions, account_id=account_id)
    if not pending:
        logger.info("[meta:%s] No pending videos in %s", account_id, cfg["video_folder"])
        return

    slot_index = int(cfg.get("schedule_slot_index", 0))
    target_videos = pending[:quantity]

    if dry_run:
        logger.info(
            "[meta:%s] %d pending video(s); previewing up to %d (buffer cap=%d days) [DRY RUN]:",
            account_id,
            len(pending),
            len(target_videos),
            max_days_ahead,
        )
        probe_idx = slot_index
        for idx, vp in enumerate(target_videos, start=1):
            meta, thumb = resolve_reel_metadata(vp, cfg)
            pub_dt, probe_idx = resolve_next_valid_slot(cfg, probe_idx)
            if pub_dt and pub_dt > horizon_dt:
                logger.info(
                    "[meta:%s] Buffer cap reached after %d Reel(s) (next slot %s exceeds %d-day limit).",
                    account_id,
                    idx - 1,
                    pub_dt.strftime("%Y-%m-%d %I:%M %p"),
                    max_days_ahead,
                )
                break
            sched_info = f" -> Schedule: {pub_dt.strftime('%Y-%m-%d %I:%M %p')}" if pub_dt else " -> Publish Now"
            logger.info(
                "  %d. %s | Post To: %s%s | After: %s | Cover: %s | Caption: %s",
                idx,
                vp.name,
                meta["post_to"],
                sched_info,
                cfg.get("after_upload", "shared_delete"),
                thumb.name if thumb else "None",
                meta["caption"].replace("\n", " / ")[:80],
            )
            probe_idx += 1
        return

    from playwright.sync_api import sync_playwright

    profile_dir = Path(cfg["profile_dir"]).expanduser()
    browser_channel = config.get("browser_channel", "chrome")
    headless = bool(config.get("headless", False))

    with sync_playwright() as p:
        context = launch_profile_context(p, profile_dir, browser_channel, headless=headless)
        page = context.pages[0] if context.pages else context.new_page()
        uploaded_count = 0
        try:
            for idx in range(0, len(target_videos), batch_size):
                batch = target_videos[idx : idx + batch_size]
                for vp in batch:
                    pub_dt, slot_index = resolve_next_valid_slot(cfg, slot_index)
                    if meta_is_sched := (str(cfg.get("visibility", "schedule")).lower() == "schedule"):
                        if pub_dt is not None and pub_dt > horizon_dt:
                            logger.info(
                                "[meta:%s] Schedule buffer is full through %d days (%s). "
                                "Stopping cleanly — tomorrow's run will replenish.",
                                account_id,
                                max_days_ahead,
                                pub_dt.strftime("%Y-%m-%d"),
                            )
                            return

                    meta, thumb = resolve_reel_metadata(vp, cfg)
                    try:
                        upload_single_reel(
                            page,
                            account_id,
                            vp,
                            meta,
                            thumb,
                            logger,
                            publish_dt=pub_dt,
                            account_cfg=cfg,
                        )
                        uploaded_count += 1
                        if meta_is_sched and pub_dt is not None:
                            meta["visibility"] = f"schedule ({pub_dt.strftime('%Y-%m-%d %H:%M')})"
                            slot_index += 1
                            cfg["schedule_slot_index"] = slot_index
                            save_meta_config(config)
                        record_upload(account_id, vp, meta)
                        cleanup_local_files(vp, thumb, cfg, logger, account_id=account_id)
                    except MetaBufferFullError as exc:
                        logger.warning("[meta:%s] Meta scheduling limit reached (%s). Stopping cleanly.", account_id, exc)
                        return
                    except Exception as exc:
                        shot = LOG_DIR / f"error_meta_{account_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
                        try:
                            page.screenshot(path=str(shot))
                        except Exception:
                            shot = None
                        logger.error("[meta:%s] Failed on %s: %s (screenshot: %s)", account_id, vp.name, exc, shot)
                        raise
        finally:
            context.close()
            logger.info("[meta:%s] Run finished (%d Reel(s) scheduled).", account_id, uploaded_count)


def plist_path_for(account_id: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_PREFIX}.{account_id}.plist"


def install_schedules(account_ids: list[str], config: dict[str, Any], logger: logging.Logger) -> None:
    """Install daily macOS launchd auto-replenish schedules for selected Meta accounts."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    for aid in account_ids:
        sched = str(config["accounts"][aid]["schedule_time"]).strip()
        match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", sched)
        if not match:
            raise ValueError(f"Invalid schedule_time '{sched}' for {aid}. Use 24-hour HH:MM.")
        hour, minute = int(match.group(1)), int(match.group(2))

        plist_path = plist_path_for(aid)
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_data = {
            "Label": f"{LAUNCHD_PREFIX}.{aid}",
            "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "--run-now", "--account", aid],
            "WorkingDirectory": str(BASE_DIR),
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "StandardOutPath": str(LOG_DIR / f"launchd_meta_{aid}_stdout.log"),
            "StandardErrorPath": str(LOG_DIR / f"launchd_meta_{aid}_stderr.log"),
            "RunAtLoad": False,
        }
        with plist_path.open("wb") as f:
            plistlib.dump(plist_data, f)
        subprocess.run(["launchctl", "unload", str(plist_path)], check=False, capture_output=True)
        subprocess.run(["launchctl", "load", str(plist_path)], check=True)
        logger.info("[meta:%s] Installed daily replenish schedule at %02d:%02d (%s)", aid, hour, minute, plist_path)


def uninstall_schedules(account_ids: list[str], logger: logging.Logger) -> None:
    """Remove daily macOS launchd schedules for selected Meta accounts."""
    for aid in account_ids:
        plist_path = plist_path_for(aid)
        if plist_path.exists():
            subprocess.run(["launchctl", "unload", str(plist_path)], check=False, capture_output=True)
            plist_path.unlink()
            logger.info("[meta:%s] Uninstalled schedule (%s)", aid, plist_path)


def print_status(config: dict[str, Any]) -> None:
    """Print status for all configured Meta Business Suite accounts."""
    extensions = {e.lower() for e in config.get("supported_extensions", [".mp4", ".mov"])}
    print(f"=== Meta Business Suite Reels Bot Status (batch_size={config.get('batch_size', 10)}) ===")
    for aid, cfg in config["accounts"].items():
        pending = get_pending_videos(cfg, extensions, account_id=aid)
        profile_ok = Path(cfg["profile_dir"]).expanduser().exists()
        sched_ok = plist_path_for(aid).exists()
        buf = compute_buffer_status(cfg)
        print(
            f"\n[{aid}] {cfg.get('name', aid)}\n"
            f"  Folder        : {cfg['video_folder']}\n"
            f"  Pending       : {len(pending)} video(s)\n"
            f"  Next slot     : {buf['next_slot_preview']}\n"
            f"  Buffer        : {buf['days_queued']}/{buf['max_days_ahead']} days queued ({buf['slots_remaining']} slots open)\n"
            f"  After upload  : {cfg.get('after_upload', 'shared_delete')}\n"
            f"  Daily run     : {cfg['schedule_time']} ({'INSTALLED' if sched_ok else 'NOT INSTALLED'})\n"
            f"  Chrome profile: {'INITIALIZED' if profile_ok else 'NOT LOGGED IN (run --login)'}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-account Meta Business Suite Reels Playwright uploader.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--login", action="store_true", help="Open Chrome to sign into Meta Business Suite")
    action.add_argument("--run-now", action="store_true", help="Upload & schedule Reels now")
    action.add_argument("--dry-run", action="store_true", help="Preview schedule slots without opening Chrome")
    action.add_argument("--install-schedule", action="store_true", help="Install daily macOS replenish schedule")
    action.add_argument("--uninstall-schedule", action="store_true", help="Remove daily macOS schedule")
    action.add_argument("--status", action="store_true", help="Show status for all Meta accounts")

    target = parser.add_mutually_exclusive_group()
    target.add_argument("--account", help="Account ID from meta_accounts.json (e.g., ig_1)")
    target.add_argument("--all", action="store_true", help="Run for all accounts in meta_accounts.json")

    args = parser.parse_args()
    logger = setup_logging()

    try:
        config = load_meta_config()
        all_ids = list(config["accounts"].keys())

        if args.status:
            print_status(config)
            return 0

        if args.account:
            if args.account not in config["accounts"]:
                raise ValueError(f"Unknown account '{args.account}'. Available: {', '.join(all_ids)}")
            selected = [args.account]
        elif args.all:
            selected = all_ids
        else:
            raise ValueError("Specify --account <id> or --all.")

        if args.login:
            if len(selected) != 1:
                raise ValueError("Use --login with a single --account <id> at a time.")
            login_account(selected[0], config, logger)
        elif args.dry_run:
            for aid in selected:
                run_account(aid, config, logger, dry_run=True)
        elif args.run_now:
            for aid in selected:
                run_account(aid, config, logger, dry_run=False)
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
