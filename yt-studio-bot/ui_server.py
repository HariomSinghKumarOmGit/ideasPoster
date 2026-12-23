#!/usr/bin/env python3
"""
Local Web UI Server for Social Automation Hub (YouTube Studio + Meta Business Suite).

Run: python3 ui_server.py
Opens http://127.0.0.1:8765 in your browser.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from gemini_timestamps import (
    _default_output_folder,
    _update_idea_item_timestamps,
    build_gemini_payload,
    clear_channel_queue,
    clear_gemini_profile_cooldown,
    delete_channel_queue,
    delete_channel_queue_item,
    extract_clean_timestamp_lines,
    is_profile_on_cooldown,
    load_channel_queues,
    load_gemini_config,
    push_channel_queue_to_mycliper,
    save_gemini_config,
    sync_queues_with_idea_profiles,
    update_channel_queue_settings,
    upsert_channel_queue_item,
)
from idea_scraper import (
    TIER_ORDER,
    clear_profile_items,
    extract_and_approve_url,
    extract_video_id,
    get_item_transcript,
    load_idea_config,
    load_profile_data,
    save_idea_config,
    search_youtube_videos,
    set_item_status,
)
from image_to_reel import convert_images_in_folder, get_pending_images
from live_preview import set_preview_headless_meta
from live_preview import clear_preview, get_preview_image_path, list_live_previews
from meta_uploader import (
    DEFAULT_META_URL,
    compute_buffer_status,
    get_pending_videos as get_meta_pending_videos,
    install_schedules as install_meta_schedules,
    load_meta_config,
    plist_path_for as meta_plist_path_for,
    save_meta_config,
    uninstall_schedules as uninstall_meta_schedules,
)
from news_scraper import (
    clear_news_items,
    install_news_schedules,
    load_news_config,
    load_news_data,
    plist_path_for_news,
    save_news_config,
    send_free_email,
    set_news_item_status,
    setup_news_logging,
    uninstall_news_schedules,
)
from pipeline_runner import launch_mycliper_ui, resolve_channel_upload_targets
from schedule_sync import auto_adjust_schedule_from_last_upload
from shared_ledger import (
    get_folder_ledger,
    get_profiles_for_folder,
    normalize_folder,
)
from studio_uploader import (
    LOG_DIR,
    compute_publish_datetime,
    get_pending_videos,
    get_thumbnails_in_folder,
    install_schedules,
    load_config,
    plist_path_for,
    save_config,
    setup_logging,
    uninstall_schedules,
)

BASE_DIR = Path(__file__).resolve().parent
UI_DIR = BASE_DIR / "ui"
AUTO_UPLOAD_CONFIG_PATH = BASE_DIR / "auto_uploader.json"
MULTI_LAUNCH_PATH = BASE_DIR / "multi_launch_presets.json"
HOST = "127.0.0.1"
PORT = 8765

LOGGER = setup_logging()
ACTIVE_JOBS: dict[str, str] = {}
LAST_STATUS: dict[str, dict[str, str]] = {}
JOBS_LOCK = threading.Lock()
AUTO_UPLOAD_LOCK = threading.Lock()
AUTO_UPLOAD_SCAN_LOCK = threading.Lock()
AUTO_UPLOAD_COOLDOWNS: dict[str, dict[str, Any]] = {}
AUTO_UPLOAD_STATE: dict[str, Any] = {
    "last_scan_at": None,
    "last_triggered": [],
    "skipped": [],
    "scanning": False,
}

DEFAULT_AUTO_UPLOAD_CFG: dict[str, Any] = {
    "enabled": True,
    "min_files": 3,
    "poll_interval_seconds": 20,
    "settle_seconds": 8,
    "cooldown_seconds": 300,
    "youtube_enabled": True,
    "instagram_enabled": True,
}


def read_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_multi_launch_presets(yt_cfg: dict[str, Any], meta_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Load saved path-based multi-launch presets, seeding from configured channels/accounts on first use."""
    if MULTI_LAUNCH_PATH.exists():
        data = read_json_file(MULTI_LAUNCH_PATH, [])
        if isinstance(data, list):
            return data

    by_folder: dict[str, dict[str, Any]] = {}
    for cid, ch in (yt_cfg.get("channels") or {}).items():
        folder = str(ch.get("video_folder") or "").strip()
        if not folder:
            continue
        norm = normalize_folder(folder)
        entry = by_folder.setdefault(
            norm,
            {
                "name": ch.get("name") or Path(folder).name or cid,
                "path": folder,
                "launch_clipper": True,
                "youtube_channel_id": cid,
                "instagram_account_id": "",
            },
        )
        if not entry.get("youtube_channel_id"):
            entry["youtube_channel_id"] = cid

    for aid, acc in (meta_cfg.get("accounts") or {}).items():
        folder = str(acc.get("video_folder") or "").strip()
        if not folder:
            continue
        norm = normalize_folder(folder)
        entry = by_folder.setdefault(
            norm,
            {
                "name": acc.get("name") or Path(folder).name or aid,
                "path": folder,
                "launch_clipper": True,
                "youtube_channel_id": "",
                "instagram_account_id": aid,
            },
        )
        if not entry.get("instagram_account_id"):
            entry["instagram_account_id"] = aid

    return list(by_folder.values())


def save_multi_launch_presets(presets: list[dict[str, Any]]) -> None:
    cleaned: list[dict[str, Any]] = []
    for item in presets:
        if not isinstance(item, dict):
            continue
        path_val = str(item.get("path") or "").strip()
        if not path_val:
            continue
        cleaned.append(
            {
                "name": str(item.get("name") or Path(path_val).name or "Target").strip(),
                "path": path_val,
                "launch_clipper": bool(item.get("launch_clipper", True)),
                "youtube_channel_id": str(item.get("youtube_channel_id") or "").strip(),
                "instagram_account_id": str(item.get("instagram_account_id") or "").strip(),
            }
        )
    tmp = MULTI_LAUNCH_PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(cleaned, f, indent=2, ensure_ascii=False)
    os.replace(tmp, MULTI_LAUNCH_PATH)


def load_auto_upload_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_AUTO_UPLOAD_CFG)
    if AUTO_UPLOAD_CONFIG_PATH.exists():
        try:
            raw = read_json_file(AUTO_UPLOAD_CONFIG_PATH, {})
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    cfg["enabled"] = bool(cfg.get("enabled", True))
    cfg["min_files"] = max(1, int(cfg.get("min_files", 3)))
    cfg["poll_interval_seconds"] = max(5, min(300, int(cfg.get("poll_interval_seconds", 20))))
    cfg["settle_seconds"] = max(0, int(cfg.get("settle_seconds", 8)))
    cfg["cooldown_seconds"] = max(30, int(cfg.get("cooldown_seconds", 300)))
    cfg["youtube_enabled"] = bool(cfg.get("youtube_enabled", True))
    cfg["instagram_enabled"] = bool(cfg.get("instagram_enabled", True))
    return cfg


def save_auto_upload_config(cfg: dict[str, Any]) -> dict[str, Any]:
    merged = load_auto_upload_config()
    merged.update(cfg)
    merged["enabled"] = bool(merged.get("enabled", True))
    merged["min_files"] = max(1, int(merged.get("min_files", 3)))
    merged["poll_interval_seconds"] = max(5, min(300, int(merged.get("poll_interval_seconds", 20))))
    merged["settle_seconds"] = max(0, int(merged.get("settle_seconds", 8)))
    merged["cooldown_seconds"] = max(30, int(merged.get("cooldown_seconds", 300)))
    merged["youtube_enabled"] = bool(merged.get("youtube_enabled", True))
    merged["instagram_enabled"] = bool(merged.get("instagram_enabled", True))
    tmp_path = AUTO_UPLOAD_CONFIG_PATH.with_suffix(".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2)
    tmp_path.replace(AUTO_UPLOAD_CONFIG_PATH)
    return merged


def get_auto_uploader_status() -> dict[str, Any]:
    cfg = load_auto_upload_config()
    with AUTO_UPLOAD_LOCK:
        state_copy = {
            "last_scan_at": AUTO_UPLOAD_STATE.get("last_scan_at"),
            "last_triggered": list(AUTO_UPLOAD_STATE.get("last_triggered", [])),
            "skipped": list(AUTO_UPLOAD_STATE.get("skipped", [])),
            "scanning": bool(AUTO_UPLOAD_STATE.get("scanning", False)),
        }
    return {**cfg, **state_copy}


def _pending_signature(files: list[Path]) -> tuple[tuple[str, int], ...]:
    sig: list[tuple[str, int]] = []
    for p in files:
        try:
            sig.append((p.name, p.stat().st_size))
        except OSError:
            sig.append((p.name, -1))
    return tuple(sig)


def _should_skip_cooldown(job_key: str, sig: tuple[tuple[str, int], ...], cooldown_sec: int, force: bool) -> str | None:
    if force:
        return None
    now = time.time()
    with JOBS_LOCK:
        last = LAST_STATUS.get(job_key)
    prev = AUTO_UPLOAD_COOLDOWNS.get(job_key)
    if not prev:
        return None
    elapsed = now - float(prev.get("launched_at", 0.0))
    if elapsed >= cooldown_sec:
        return None
    prev_names = {name for name, _ in prev.get("signature", ())}
    curr_names = {name for name, _ in sig}
    # If new files arrived since last launch and last run didn't error, allow immediate re-trigger.
    if last and last.get("status") == "error":
        if curr_names - prev_names:
            return None
        return f"Cooldown ({int(cooldown_sec - elapsed)}s left after error)"
    if sig == prev.get("signature"):
        return f"Cooldown ({int(cooldown_sec - elapsed)}s left; same files)"
    return None


def scan_and_trigger_auto_uploads(force: bool = False) -> dict[str, Any]:
    """Scan all YouTube & Meta video folders and launch uploaders when >= min_files settled clips exist."""
    if not AUTO_UPLOAD_SCAN_LOCK.acquire(blocking=False):
        return {"ok": True, "busy": True, "triggered": [], "skipped": [], "message": "Auto-upload scan already in progress."}
    try:
        cfg = load_auto_upload_config()
        if not cfg["enabled"] and not force:
            return {"ok": True, "triggered": [], "skipped": [], "message": "Auto-uploader is paused."}

        with AUTO_UPLOAD_LOCK:
            AUTO_UPLOAD_STATE["scanning"] = True

        min_files = cfg["min_files"]
        settle_sec = float(cfg["settle_seconds"])
        cooldown_sec = int(cfg["cooldown_seconds"])
        triggered: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        if cfg["youtube_enabled"]:
            yt_cfg = load_config()
            yt_exts = {e.lower() for e in yt_cfg.get("supported_extensions", [".mp4", ".mov"])}
            for cid, ccfg in yt_cfg.get("channels", {}).items():
                job_key = f"youtube:{cid}"
                name = str(ccfg.get("name", cid))
                profile_dir = Path(ccfg["profile_dir"]).expanduser()
                if not (profile_dir.exists() and any(profile_dir.iterdir())):
                    continue
                pending = get_pending_videos(ccfg, yt_exts, channel_id=cid, min_age_seconds=settle_sec)
                if len(pending) < min_files:
                    continue
                with JOBS_LOCK:
                    if job_key in ACTIVE_JOBS:
                        skipped.append({"job": job_key, "name": name, "count": len(pending), "reason": "Already uploading"})
                        continue
                sig = _pending_signature(pending)
                cd_reason = _should_skip_cooldown(job_key, sig, cooldown_sec, force=force)
                if cd_reason:
                    skipped.append({"job": job_key, "name": name, "count": len(pending), "reason": cd_reason})
                    continue
                ok, existing = run_background_subprocess(
                    job_key,
                    f"Auto-uploading ({len(pending)} files)...",
                    "studio_uploader.py",
                    ["--run-now", "--channel", cid],
                    done_message=f"Auto-upload finished ({name}).",
                )
                if ok:
                    AUTO_UPLOAD_COOLDOWNS[job_key] = {"signature": sig, "launched_at": time.time()}
                    triggered.append({"job": job_key, "name": name, "count": len(pending)})
                    LOGGER.info("[auto-uploader] Triggered %s (%s) — %d settled pending file(s) >= %d.", job_key, name, len(pending), min_files)
                else:
                    skipped.append({"job": job_key, "name": name, "count": len(pending), "reason": existing or "Busy"})

        if cfg["instagram_enabled"]:
            meta_cfg = load_meta_config()
            meta_exts = {e.lower() for e in meta_cfg.get("supported_extensions", [".mp4", ".mov"])}
            for aid, acfg in meta_cfg.get("accounts", {}).items():
                job_key = f"instagram:{aid}"
                name = str(acfg.get("name", aid))
                profile_dir = Path(acfg["profile_dir"]).expanduser()
                if not (profile_dir.exists() and any(profile_dir.iterdir())):
                    continue
                pending = get_meta_pending_videos(acfg, meta_exts, account_id=aid, min_age_seconds=settle_sec)
                if len(pending) < min_files:
                    continue
                with JOBS_LOCK:
                    if job_key in ACTIVE_JOBS:
                        skipped.append({"job": job_key, "name": name, "count": len(pending), "reason": "Already uploading"})
                        continue
                sig = _pending_signature(pending)
                cd_reason = _should_skip_cooldown(job_key, sig, cooldown_sec, force=force)
                if cd_reason:
                    skipped.append({"job": job_key, "name": name, "count": len(pending), "reason": cd_reason})
                    continue
                ok, existing = run_background_subprocess(
                    job_key,
                    f"Auto-uploading ({len(pending)} Reels)...",
                    "meta_uploader.py",
                    ["--run-now", "--account", aid],
                    done_message=f"Auto-upload Reels finished ({name}).",
                    log_filename="meta_uploader.log",
                )
                if ok:
                    AUTO_UPLOAD_COOLDOWNS[job_key] = {"signature": sig, "launched_at": time.time()}
                    triggered.append({"job": job_key, "name": name, "count": len(pending)})
                    LOGGER.info("[auto-uploader] Triggered %s (%s) — %d settled pending file(s) >= %d.", job_key, name, len(pending), min_files)
                else:
                    skipped.append({"job": job_key, "name": name, "count": len(pending), "reason": existing or "Busy"})

        now_iso = time.strftime("%Y-%m-%d %H:%M:%S")
        with AUTO_UPLOAD_LOCK:
            AUTO_UPLOAD_STATE["last_scan_at"] = now_iso
            if triggered:
                AUTO_UPLOAD_STATE["last_triggered"] = triggered
            AUTO_UPLOAD_STATE["skipped"] = skipped
            AUTO_UPLOAD_STATE["scanning"] = False

        if triggered:
            names = ", ".join(f"{t['name']} ({t['count']})" for t in triggered)
            msg = f"Auto-uploader launched: {names}"
        else:
            msg = f"Scanned folders (threshold: {min_files}+ settled files). Nothing new to launch."
        return {"ok": True, "triggered": triggered, "skipped": skipped, "message": msg}
    except Exception as exc:
        LOGGER.error("[auto-uploader] Scan failed: %s", exc)
        with AUTO_UPLOAD_LOCK:
            AUTO_UPLOAD_STATE["scanning"] = False
        return {"ok": False, "triggered": [], "skipped": [], "error": str(exc), "message": str(exc)}
    finally:
        AUTO_UPLOAD_SCAN_LOCK.release()


def _auto_upload_watcher_loop() -> None:
    time.sleep(1.5)
    while True:
        try:
            cfg = load_auto_upload_config()
            if cfg["enabled"]:
                scan_and_trigger_auto_uploads(force=False)
            interval = max(5, min(300, int(cfg.get("poll_interval_seconds", 20))))
        except Exception as exc:
            LOGGER.error("[auto-uploader] Watcher loop error: %s", exc)
            interval = 20
        time.sleep(interval)


def get_tail_logs(limit: int = 90, filename: str = "studio_uploader.log") -> list[str]:
    log_file = LOG_DIR / filename
    if not log_file.exists():
        return []
    lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    return lines[-limit:]


def _lightweight_idea_item(item: dict[str, Any]) -> dict[str, Any]:
    """Strip full multi-hundred-KB transcript body from polling state payload."""
    txt = str(item.get("transcript_text") or "")
    out = {k: v for k, v in item.items() if k != "transcript_text"}
    out["has_transcript"] = bool(txt or item.get("has_transcript"))
    out["transcript_preview"] = txt[:240]
    return out


def _parse_keywords(raw_keywords: Any) -> list[str]:
    if isinstance(raw_keywords, list):
        return [str(k).strip() for k in raw_keywords if str(k).strip()]
    if isinstance(raw_keywords, str):
        parts = [p.strip() for line in raw_keywords.splitlines() for p in line.split(",")]
        return [p for p in parts if p]
    return []


def _parse_news_websites(raw_websites: Any) -> list[dict[str, str]]:
    if isinstance(raw_websites, list):
        out: list[dict[str, str]] = []
        for row in raw_websites:
            if isinstance(row, dict) and str(row.get("url") or "").strip():
                out.append(
                    {
                        "name": str(row.get("name") or row.get("url")).strip(),
                        "url": str(row["url"]).strip(),
                    }
                )
        return out
    if isinstance(raw_websites, str):
        out = []
        for line in raw_websites.splitlines():
            s = line.strip()
            if not s:
                continue
            if "|" in s:
                name, url = s.split("|", 1)
                if url.strip():
                    out.append({"name": name.strip() or url.strip(), "url": url.strip()})
            else:
                out.append({"name": s, "url": s})
        return out
    return []


def _parse_line_urls(raw_urls: Any) -> list[str]:
    if isinstance(raw_urls, list):
        return [str(u).strip() for u in raw_urls if str(u).strip()]
    if isinstance(raw_urls, str):
        return [u.strip() for u in raw_urls.splitlines() if u.strip()]
    return []


def _build_shared_folder_info(folder: str, current_key: str) -> dict[str, Any]:
    if not folder.strip():
        return {"is_shared": False, "peers": [], "needs_shared_delete": False}
    profiles = get_profiles_for_folder(folder)
    peers = [p for p in profiles if p["key"] != current_key]
    needs_shared_delete = bool(peers) and any(p["after_upload"] == "delete" for p in profiles)
    return {
        "is_shared": bool(peers),
        "normalized_folder": normalize_folder(folder),
        "peers": peers,
        "all_profiles": profiles,
        "needs_shared_delete": needs_shared_delete,
    }


def _annotate_pending_files(pending: list[Path], folder: str) -> list[dict[str, Any]]:
    ledger = get_folder_ledger(folder)
    out: list[dict[str, Any]] = []
    for p in pending[:60]:
        entry = ledger.get(p.name, {})
        out.append(
            {
                "name": p.name,
                "uploaded_by": list(entry.get("uploaded_by", [])),
            }
        )
    return out


def build_state() -> dict[str, Any]:
    with JOBS_LOCK:
        yt_running = any(k.startswith("youtube:") for k in ACTIVE_JOBS)
        meta_running = any(k.startswith("instagram:") for k in ACTIVE_JOBS)

    config = load_config()
    if not yt_running:
        yt_changed = False
        for cid, cfg in config.get("channels", {}).items():
            if auto_adjust_schedule_from_last_upload(cfg, LOG_DIR / f"{cid}_uploaded.json", min_lead_minutes=15):
                yt_changed = True
        if yt_changed:
            save_config(config)

    extensions = {e.lower() for e in config.get("supported_extensions", [".mp4", ".mov"])}
    channels_out: dict[str, Any] = {}

    for cid, cfg in config.get("channels", {}).items():
        pending = get_pending_videos(cfg, extensions, channel_id=cid)
        thumbs = get_thumbnails_in_folder(cfg.get("thumbnail_folder", ""))
        uploads_data = read_json_file(LOG_DIR / f"{cid}_uploaded.json", {"uploads": []})
        profile_dir = Path(cfg["profile_dir"]).expanduser()
        job_key = f"youtube:{cid}"
        with JOBS_LOCK:
            running_job = ACTIVE_JOBS.get(job_key)
            last_status = LAST_STATUS.get(job_key)

        try:
            next_dt = compute_publish_datetime(cfg, int(cfg.get("schedule_slot_index", 0)))
            next_publish_preview = next_dt.strftime("%Y-%m-%d %I:%M %p") if next_dt else ""
        except Exception:
            next_publish_preview = "Invalid date/slots"

        channels_out[cid] = {
            **cfg,
            "pending_count": len(pending),
            "pending_files": [p.name for p in pending[:60]],
            "pending_items": _annotate_pending_files(pending, cfg.get("video_folder", "")),
            "thumbnail_count": len(thumbs),
            "uploaded_count": len(uploads_data.get("uploads", [])),
            "recent_uploads": list(reversed(uploads_data.get("uploads", [])))[:20],
            "profile_initialized": profile_dir.exists() and any(profile_dir.iterdir()) if profile_dir.exists() else False,
            "schedule_installed": plist_path_for(cid).exists(),
            "running_job": running_job,
            "last_status": last_status,
            "next_publish_preview": next_publish_preview,
            "shared_info": _build_shared_folder_info(cfg.get("video_folder", ""), job_key),
        }

    meta_config = load_meta_config()
    if not meta_running:
        meta_changed = False
        for aid, cfg in meta_config.get("accounts", {}).items():
            if auto_adjust_schedule_from_last_upload(cfg, LOG_DIR / f"meta_{aid}_uploaded.json", min_lead_minutes=25):
                meta_changed = True
        if meta_changed:
            save_meta_config(meta_config)

    meta_extensions = {e.lower() for e in meta_config.get("supported_extensions", [".mp4", ".mov"])}
    meta_out: dict[str, Any] = {}

    for aid, cfg in meta_config.get("accounts", {}).items():
        pending = get_meta_pending_videos(cfg, meta_extensions, account_id=aid)
        thumbs = get_thumbnails_in_folder(cfg.get("thumbnail_folder", ""))
        uploads_data = read_json_file(LOG_DIR / f"meta_{aid}_uploaded.json", {"uploads": []})
        profile_dir = Path(cfg["profile_dir"]).expanduser()
        job_key = f"instagram:{aid}"
        with JOBS_LOCK:
            running_job = ACTIVE_JOBS.get(job_key)
            last_status = LAST_STATUS.get(job_key)

        buffer_info = compute_buffer_status(cfg)
        pending_imgs = get_pending_images(cfg.get("image_watch_folder", ""))

        meta_out[aid] = {
            **cfg,
            "pending_count": len(pending),
            "pending_files": [p.name for p in pending[:60]],
            "pending_items": _annotate_pending_files(pending, cfg.get("video_folder", "")),
            "pending_image_count": len(pending_imgs),
            "pending_images": [p.name for p in pending_imgs[:60]],
            "thumbnail_count": len(thumbs),
            "uploaded_count": len(uploads_data.get("uploads", [])),
            "recent_uploads": list(reversed(uploads_data.get("uploads", [])))[:20],
            "profile_initialized": profile_dir.exists() and any(profile_dir.iterdir()) if profile_dir.exists() else False,
            "schedule_installed": meta_plist_path_for(aid).exists(),
            "running_job": running_job,
            "last_status": last_status,
            "next_publish_preview": buffer_info.get("next_slot_preview", ""),
            "buffer": buffer_info,
            "shared_info": _build_shared_folder_info(cfg.get("video_folder", ""), job_key),
        }

    idea_cfg = load_idea_config()
    channel_queues_doc = load_channel_queues()
    channel_queues_map = channel_queues_doc.get("queues", {})
    idea_out: dict[str, Any] = {}
    for pid, cfg in idea_cfg.get("profiles", {}).items():
        pdata = load_profile_data(pid)
        raw_items = list(pdata.get("items", {}).values())
        unattended = [
            _lightweight_idea_item(it)
            for it in raw_items
            if it.get("status") != "approved"
        ]
        approved = [
            _lightweight_idea_item(it)
            for it in raw_items
            if it.get("status") == "approved"
        ]
        unattended.sort(
            key=lambda x: (
                TIER_ORDER.get(x.get("tier", "decent"), 9),
                -int(x.get("virality_score", 0)),
                -int(x.get("duration_seconds", 0)),
            )
        )
        approved.sort(
            key=lambda x: (
                str(x.get("approved_at") or ""),
                -TIER_ORDER.get(x.get("tier", "decent"), 9),
            ),
            reverse=True,
        )
        profile_dir = Path(cfg["profile_dir"]).expanduser()
        job_key = f"extract_youtube:{pid}"
        gem_job_key = f"gemini:{pid}"
        pipe_job_key = f"pipeline:{pid}"
        with JOBS_LOCK:
            running_job = ACTIVE_JOBS.get(job_key)
            last_status = LAST_STATUS.get(job_key)
            gem_running_job = ACTIVE_JOBS.get(gem_job_key)
            gem_last_status = LAST_STATUS.get(gem_job_key)
            pipe_running_job = ACTIVE_JOBS.get(pipe_job_key)
            pipe_last_status = LAST_STATUS.get(pipe_job_key)
        if not pipe_running_job and _is_pid_file_alive(LOG_DIR / f"term_{_safe_job_slug(pipe_job_key)}.pid"):
            pipe_running_job = "Running in local Terminal..."

        ch_queue = channel_queues_map.get(
            pid,
            {
                "profile_id": pid,
                "name": cfg.get("name", pid),
                "output_folder": cfg.get("output_folder") or _default_output_folder(pid, cfg.get("name", pid)),
                "subfolder_per_video": False,
                "items": [],
            },
        )
        resolved_targets = resolve_channel_upload_targets(pid, cfg)

        idea_out[pid] = {
            **cfg,
            "output_folder": cfg.get("output_folder") or ch_queue.get("output_folder", ""),
            "custom_prompt": cfg.get("custom_prompt", ""),
            "gem_url": cfg.get("gem_url", ""),
            "resolved_targets": resolved_targets,
            "profile_initialized": profile_dir.exists() and any(profile_dir.iterdir()) if profile_dir.exists() else False,
            "running_job": running_job,
            "last_status": last_status,
            "gemini_running_job": gem_running_job,
            "gemini_last_status": gem_last_status,
            "pipeline_running_job": pipe_running_job,
            "pipeline_last_status": pipe_last_status,
            "queue": ch_queue,
            "queue_count": len(ch_queue.get("items", [])),
            "unattended_items": unattended,
            "approved_items": approved,
            "unattended_count": len(unattended),
            "approved_count": len(approved),
            "dismissed_count": len(pdata.get("dismissed_ids", [])),
            "top_notch_count": sum(1 for x in unattended if x.get("tier") == "top_notch"),
            "premium_count": sum(1 for x in unattended if x.get("tier") == "premium"),
            "last_scraped_at": pdata.get("last_scraped_at"),
            "last_scrape_summary": pdata.get("last_scrape_summary", ""),
        }

    gemini_cfg = load_gemini_config()
    gemini_out: dict[str, Any] = {}
    for gid, gcfg in gemini_cfg.get("profiles", {}).items():
        pdir = Path(gcfg["profile_dir"]).expanduser()
        g_job_key = f"gemini_login:{gid}"
        with JOBS_LOCK:
            g_running = ACTIVE_JOBS.get(g_job_key)
            g_status = LAST_STATUS.get(g_job_key)
        gemini_out[gid] = {
            **gcfg,
            "profile_initialized": pdir.exists() and any(pdir.iterdir()) if pdir.exists() else False,
            "on_cooldown": is_profile_on_cooldown(gcfg),
            "running_job": g_running,
            "last_status": g_status,
        }

    news_cfg = load_news_config()
    news_out: dict[str, Any] = {}
    for pid, cfg in news_cfg.get("profiles", {}).items():
        ndata = load_news_data(pid)
        raw_items = list(ndata.get("items", {}).values())
        unattended = [it for it in raw_items if it.get("status") != "approved"]
        approved = [it for it in raw_items if it.get("status") == "approved"]
        unattended.sort(key=lambda x: (int(x.get("psychology_score", 0)), int(x.get("coverage_count", 1))), reverse=True)
        approved.sort(key=lambda x: str(x.get("approved_at") or ""), reverse=True)
        profile_dir = Path(cfg["profile_dir"]).expanduser()
        job_key = f"extract_news:{pid}"
        with JOBS_LOCK:
            running_job = ACTIVE_JOBS.get(job_key)
            last_status = LAST_STATUS.get(job_key)

        news_out[pid] = {
            **{k: v for k, v in cfg.items() if k != "gmail_app_password"},
            "gmail_app_password_set": bool(str(cfg.get("gmail_app_password") or "").strip()),
            "profile_initialized": profile_dir.exists() and any(profile_dir.iterdir()) if profile_dir.exists() else False,
            "schedule_installed": plist_path_for_news(pid).exists(),
            "running_job": running_job,
            "last_status": last_status,
            "unattended_items": unattended,
            "approved_items": approved,
            "unattended_count": len(unattended),
            "approved_count": len(approved),
            "dismissed_count": len(ndata.get("dismissed_ids", [])),
            "last_scraped_at": ndata.get("last_scraped_at"),
            "last_scrape_summary": ndata.get("last_scrape_summary", ""),
            "last_export_path": ndata.get("last_export_path", ""),
            "has_pack": bool(ndata.get("last_pack_text")),
        }

    return {
        "batch_size": config.get("batch_size", 15),
        "meta_batch_size": meta_config.get("batch_size", 10),
        "headless": config.get("headless", False),
        "channels": channels_out,
        "meta_accounts": meta_out,
        "idea_profiles": idea_out,
        "news_profiles": news_out,
        "gemini_profiles": gemini_out,
        "gemini_delay_sec": gemini_cfg.get("delay_between_videos_sec", 18),
        "channel_queues": channel_queues_map,
        "active_mycliper_channel": channel_queues_doc.get("active_channel_id", ""),
        "multi_launch_presets": load_multi_launch_presets(config, meta_config),
        "viral_pairs": build_viral_pairs(config, meta_config),
        "logs": get_tail_logs(),
        "idea_logs": get_tail_logs(filename="idea_scraper.log"),
        "news_logs": get_tail_logs(filename="news_scraper.log"),
        "gemini_logs": get_tail_logs(filename="gemini_timestamps.log"),
        "pipeline_logs": get_tail_logs(filename="pipeline_runner.log"),
        "auto_uploader": get_auto_uploader_status(),
    }


def pick_folder_dialog(initial_path: str = "", prompt: str = "Select Folder") -> str | None:
    """Open native macOS folder picker via osascript and return POSIX path or None if cancelled."""
    escaped_prompt = prompt.replace("\\", "\\\\").replace('"', '\\"')
    script = f'POSIX path of (choose folder with prompt "{escaped_prompt}")'
    if initial_path:
        p = Path(initial_path).expanduser()
        if p.exists() and p.is_dir():
            escaped_dir = str(p).replace("\\", "\\\\").replace('"', '\\"')
            script = (
                f'POSIX path of (choose folder with prompt "{escaped_prompt}" '
                f'default location (POSIX file "{escaped_dir}"))'
            )
    res = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return None
    chosen = res.stdout.strip().rstrip("/")
    return chosen or None


def pick_files_dialog(initial_path: str = "", prompt: str = "Select Viral Video Clips") -> list[str]:
    """Open native macOS multi-file picker via osascript and return selected POSIX file paths."""
    escaped_prompt = prompt.replace("\\", "\\\\").replace('"', '\\"')
    default_clause = ""
    if initial_path:
        p = Path(initial_path).expanduser()
        if p.exists() and p.is_dir():
            escaped_dir = str(p).replace("\\", "\\\\").replace('"', '\\"')
            default_clause = f' default location (POSIX file "{escaped_dir}")'
    script = (
        f'set chosenFiles to choose file with prompt "{escaped_prompt}" '
        f'of type {{"public.movie"}}{default_clause} with multiple selections allowed\n'
        'set outPaths to {}\n'
        'repeat with f in chosenFiles\n'
        '  set end of outPaths to POSIX path of f\n'
        'end repeat\n'
        'set AppleScript\'s text item delimiters to linefeed\n'
        'return outPaths as text'
    )
    res = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return []
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def build_viral_pairs(yt_cfg: dict[str, Any], meta_cfg: dict[str, Any]) -> dict[str, Any]:
    """Return connected YouTube <-> Instagram mappings (shared video_folder or multi_launch preset)."""
    yt_to_ig: dict[str, list[str]] = {}
    ig_to_yt: dict[str, list[str]] = {}

    yt_channels = yt_cfg.get("channels", {})
    ig_accounts = meta_cfg.get("accounts", {})

    def _link(cid: str, aid: str) -> None:
        if cid in yt_channels and aid in ig_accounts:
            yt_to_ig.setdefault(cid, [])
            if aid not in yt_to_ig[cid]:
                yt_to_ig[cid].append(aid)
            ig_to_yt.setdefault(aid, [])
            if cid not in ig_to_yt[aid]:
                ig_to_yt[aid].append(cid)

    for cid, c_cfg in yt_channels.items():
        c_folder = str(c_cfg.get("video_folder", "")).strip()
        if not c_folder:
            continue
        c_norm = normalize_folder(c_folder)
        for aid, a_cfg in ig_accounts.items():
            a_folder = str(a_cfg.get("video_folder", "")).strip()
            if a_folder and normalize_folder(a_folder) == c_norm:
                _link(cid, aid)

    for preset in load_multi_launch_presets(yt_cfg, meta_cfg):
        cid = str(preset.get("youtube_channel_id") or "").strip()
        aid = str(preset.get("instagram_account_id") or "").strip()
        if cid and aid:
            _link(cid, aid)

    return {"yt_to_ig": yt_to_ig, "ig_to_yt": ig_to_yt}


def compute_viral_schedule(
    file_paths: list[str],
    first_publish_now: bool = True,
    clips_per_day: int = 2,
    slot_times: list[str] | None = None,
    min_lead_minutes: int = 20,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Build a viral upload schedule (optional 1st clip Publish Now, then N clips/day from Today)."""
    parsed_slots: list[tuple[int, int]] = []
    for raw in slot_times or ["11:30", "21:30"]:
        s = str(raw).strip()
        if not s:
            continue
        try:
            h_s, m_s = s.split(":", 1)
            h, m = int(h_s), int(m_s)
            if 0 <= h <= 23 and 0 <= m <= 59:
                parsed_slots.append((h, m))
        except ValueError:
            continue
    if not parsed_slots:
        parsed_slots = [(11, 30), (21, 30)]
    parsed_slots = sorted(set(parsed_slots))

    per_day = max(1, int(clips_per_day or 2))
    daily_slots = parsed_slots[:per_day]
    # If user requested more clips_per_day than slot_times provided, space extra slots every 2h after last slot
    while len(daily_slots) < per_day:
        last_h, last_m = daily_slots[-1]
        next_h = (last_h + 2) % 24
        cand = (next_h, last_m)
        if cand not in daily_slots:
            daily_slots.append(cand)
        else:
            daily_slots.append(((last_h + 1) % 24, (last_m + 30) % 60))
    daily_slots = sorted(daily_slots)

    now_dt = now or datetime.now()
    min_dt = now_dt + timedelta(minutes=min_lead_minutes)
    today_date = now_dt.date()

    items: list[dict[str, Any]] = []
    remaining = [str(p).strip() for p in file_paths if str(p).strip()]
    if not remaining:
        return items

    if first_publish_now:
        first_path = remaining.pop(0)
        items.append(
            {
                "path": first_path,
                "filename": Path(first_path).name,
                "mode": "publish_now",
                "publish_at": None,
                "display_label": "Publish Now (Public / Share)",
            }
        )

    day_offset = 0
    slot_cursor = 0
    for path_str in remaining:
        assigned_dt: datetime | None = None
        while assigned_dt is None and day_offset < 365:
            target_date = today_date + timedelta(days=day_offset)
            while slot_cursor < len(daily_slots):
                h, m = daily_slots[slot_cursor]
                slot_cursor += 1
                cand = datetime(target_date.year, target_date.month, target_date.day, h, m)
                if cand >= min_dt:
                    assigned_dt = cand
                    break
            if assigned_dt is None:
                day_offset += 1
                slot_cursor = 0

        if assigned_dt is None:
            assigned_dt = min_dt
        day_diff = (assigned_dt.date() - today_date).days
        if day_diff == 0:
            day_tag = "Today"
        elif day_diff == 1:
            day_tag = "Tomorrow"
        else:
            day_tag = assigned_dt.strftime("%a %b %d")

        items.append(
            {
                "path": path_str,
                "filename": Path(path_str).name,
                "mode": "schedule",
                "publish_at": assigned_dt.strftime("%Y-%m-%d %H:%M"),
                "display_label": f"{day_tag} at {assigned_dt.strftime('%I:%M %p')}",
            }
        )
    return items


def _caffeinate_cmd(cmd: list[str]) -> list[str]:
    """Wrap a command with macOS caffeinate -dims so idle sleep/App Nap never throttles it."""
    if sys.platform == "darwin" and Path("/usr/bin/caffeinate").exists():
        return ["/usr/bin/caffeinate", "-dims", *cmd]
    return cmd


def _safe_job_slug(job_key: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", job_key).strip("_") or "job"


def _is_pid_file_alive(pid_file: Path) -> bool:
    if not pid_file.exists():
        return False
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except (ValueError, ProcessLookupError, PermissionError, OSError):
        return False


def run_background_subprocess(
    job_key: str,
    label: str,
    script_name: str,
    args: list[str],
    done_message: str = "Upload finished.",
    log_filename: str = "studio_uploader.log",
) -> tuple[bool, str | None]:
    with JOBS_LOCK:
        if job_key in ACTIVE_JOBS:
            return False, ACTIVE_JOBS[job_key]
        ACTIVE_JOBS[job_key] = label
        LAST_STATUS.pop(job_key, None)

    def _worker() -> None:
        try:
            cmd = _caffeinate_cmd([sys.executable, str(BASE_DIR / script_name), *args])
            proc = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                check=False,
            )
            with JOBS_LOCK:
                if proc.returncode == 0:
                    LAST_STATUS[job_key] = {"status": "ok", "message": done_message}
                else:
                    tail = [line for line in get_tail_logs(15, filename=log_filename) if "[ERROR]" in line]
                    msg = tail[-1] if tail else f"Task exited with code {proc.returncode}. Check Activity Log."
                    LAST_STATUS[job_key] = {"status": "error", "message": msg}
        except Exception as exc:
            with JOBS_LOCK:
                LAST_STATUS[job_key] = {"status": "error", "message": str(exc)}
        finally:
            with JOBS_LOCK:
                ACTIVE_JOBS.pop(job_key, None)

    threading.Thread(target=_worker, daemon=True).start()
    return True, None


def run_in_local_terminal(
    job_key: str,
    label: str,
    script_name: str,
    args: list[str],
    done_message: str = "Pipeline finished.",
    log_filename: str = "pipeline_runner.log",
) -> tuple[bool, str | None]:
    """Launch a job in a real local Terminal.app window (with caffeinate) so leaving the webpage never slows or stops it."""
    if sys.platform != "darwin":
        return run_background_subprocess(job_key, label, script_name, args, done_message=done_message, log_filename=log_filename)

    slug = _safe_job_slug(job_key)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    pid_file = LOG_DIR / f"term_{slug}.pid"
    rc_file = LOG_DIR / f"term_{slug}.rc"
    runner_sh = LOG_DIR / f"term_{slug}.sh"

    with JOBS_LOCK:
        if job_key in ACTIVE_JOBS:
            return False, ACTIVE_JOBS[job_key]
        if _is_pid_file_alive(pid_file):
            return False, "Already running in local Terminal"
        ACTIVE_JOBS[job_key] = label
        LAST_STATUS.pop(job_key, None)

    rc_file.unlink(missing_ok=True)
    pid_file.unlink(missing_ok=True)

    full_cmd = _caffeinate_cmd([sys.executable, str(BASE_DIR / script_name), *args])
    cmd_str = " ".join(shlex.quote(part) for part in full_cmd)
    script_body = f"""#!/bin/bash
cd {shlex.quote(str(BASE_DIR))}
echo $$ > {shlex.quote(str(pid_file))}
cleanup() {{
  rc=$?
  echo "$rc" > {shlex.quote(str(rc_file))}
  rm -f {shlex.quote(str(pid_file))}
}}
trap cleanup EXIT
echo "=================================================="
echo "AutoHub Queue Runner: {job_key}"
echo "Safe to leave or close the webpage — running at full speed in Terminal."
echo "=================================================="
{cmd_str}
rc=$?
echo ""
echo "=================================================="
echo "Finished with exit code $rc."
echo "=================================================="
exit $rc
"""
    runner_sh.write_text(script_body, encoding="utf-8")
    runner_sh.chmod(0o755)

    apple_cmd = f"bash {shlex.quote(str(runner_sh))}"
    escaped_apple_cmd = apple_cmd.replace("\\", "\\\\").replace('"', '\\"')
    osa = subprocess.run(
        [
            "osascript",
            "-e", 'tell application "Terminal"',
            "-e", "activate",
            "-e", f'do script "{escaped_apple_cmd}"',
            "-e", "end tell",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if osa.returncode != 0:
        LOGGER.warning("Could not open Terminal.app (%s); falling back to detached caffeinate runner.", osa.stderr.strip())
        with JOBS_LOCK:
            ACTIVE_JOBS.pop(job_key, None)
        return run_background_subprocess(job_key, label, script_name, args, done_message=done_message, log_filename=log_filename)

    def _watch_terminal_job() -> None:
        try:
            # Wait briefly for Terminal to write the PID file
            deadline = time.time() + 15.0
            while time.time() < deadline and not pid_file.exists() and not rc_file.exists():
                time.sleep(0.3)

            while _is_pid_file_alive(pid_file):
                time.sleep(1.5)

            rc = 0
            if rc_file.exists():
                try:
                    rc = int(rc_file.read_text(encoding="utf-8").strip())
                except ValueError:
                    rc = 1

            with JOBS_LOCK:
                if rc == 0:
                    LAST_STATUS[job_key] = {"status": "ok", "message": done_message}
                else:
                    tail = [line for line in get_tail_logs(15, filename=log_filename) if "[ERROR]" in line]
                    msg = tail[-1] if tail else f"Terminal task exited with code {rc}. Check Terminal or Activity Log."
                    LAST_STATUS[job_key] = {"status": "error", "message": msg}
        except Exception as exc:
            with JOBS_LOCK:
                LAST_STATUS[job_key] = {"status": "error", "message": str(exc)}
        finally:
            with JOBS_LOCK:
                ACTIVE_JOBS.pop(job_key, None)

    threading.Thread(target=_watch_terminal_job, daemon=True).start()
    return True, None


def open_login_browser(
    job_key: str,
    profile_dir_str: str,
    browser_channel: str,
    start_url: str,
) -> tuple[bool, str | None]:
    """Open Chrome with a persistent profile until the user closes it."""
    with JOBS_LOCK:
        if job_key in ACTIVE_JOBS:
            return False, ACTIVE_JOBS[job_key]
        ACTIVE_JOBS[job_key] = "Logging in (close Chrome window when done)"
        LAST_STATUS.pop(job_key, None)

    def _worker() -> None:
        try:
            from playwright.sync_api import sync_playwright

            profile_dir = Path(profile_dir_str).expanduser()
            profile_dir.mkdir(parents=True, exist_ok=True)

            with sync_playwright() as p:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    channel=browser_channel,
                    headless=False,
                    args=["--disable-blink-features=AutomationControlled"],
                    viewport={"width": 1320, "height": 880},
                )
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(start_url, wait_until="domcontentloaded")
                while context.pages:
                    try:
                        context.pages[0].wait_for_timeout(500)
                    except Exception:
                        break
                context.close()
            LOGGER.info("[%s] Login browser closed; session saved.", job_key)
        except Exception as exc:
            LOGGER.error("[%s] Login browser error: %s", job_key, exc)
        finally:
            with JOBS_LOCK:
                ACTIVE_JOBS.pop(job_key, None)

    threading.Thread(target=_worker, daemon=True).start()
    return True, None


def _parse_slots(raw_slots: Any) -> list[str]:
    if isinstance(raw_slots, str):
        return [s.strip() for s in raw_slots.split(",") if s.strip()]
    if isinstance(raw_slots, list):
        return [str(s).strip() for s in raw_slots if str(s).strip()]
    return []


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return  # Keep console clean

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/state":
            try:
                self._send_json(HTTPStatus.OK, build_state())
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if parsed.path == "/api/live_previews":
            try:
                self._send_json(HTTPStatus.OK, {"ok": True, "items": list_live_previews()})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        if parsed.path.startswith("/api/live_preview_image/"):
            key = parsed.path[len("/api/live_preview_image/"):].split("?")[0].strip()
            img_path = get_preview_image_path(key)
            if img_path is None:
                self.send_error(HTTPStatus.NOT_FOUND, "Preview image not found")
                return
            try:
                body = img_path.read_bytes()
            except Exception:
                self.send_error(HTTPStatus.NOT_FOUND, "Preview image unavailable")
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/idea/transcript":
            try:
                qs = parse_qs(parsed.query)
                pid = str((qs.get("profile_id") or [""])[0]).strip()
                vid = str((qs.get("video_id") or [""])[0]).strip()
                if not pid or not vid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "profile_id and video_id are required"})
                    return
                res = get_item_transcript(pid, vid)
                self._send_json(HTTPStatus.OK, {"ok": True, **res})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/api/idea/prompt_pack":
            try:
                qs = parse_qs(parsed.query)
                pid = str((qs.get("profile_id") or [""])[0]).strip()
                vid = str((qs.get("video_id") or [""])[0]).strip()
                if not pid or not vid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "profile_id and video_id are required"})
                    return
                cfg = load_idea_config()
                pcfg = cfg.get("profiles", {}).get(pid)
                if not pcfg:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown idea profile '{pid}'"})
                    return
                pdata = load_profile_data(pid)
                item = pdata.get("items", {}).get(vid)
                if not item:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Video '{vid}' not found"})
                    return
                if not item.get("transcript_text"):
                    tr = get_item_transcript(pid, vid)
                    item["transcript_text"] = tr.get("transcript_text", "")
                prompt_text, transcript_block = build_gemini_payload(item, str(pcfg.get("custom_prompt") or ""))
                full_pack = f"{prompt_text}\n\n---\n{transcript_block}"
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "prompt_text": prompt_text,
                        "transcript_block": transcript_block,
                        "full_pack": full_pack,
                    },
                )
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path == "/api/news/pack":
            try:
                qs = parse_qs(parsed.query)
                pid = str((qs.get("profile_id") or [""])[0]).strip()
                fmt = str((qs.get("format") or ["json"])[0]).strip().lower()
                if not pid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "profile_id is required"})
                    return
                ndata = load_news_data(pid)
                pack_text = str(ndata.get("last_pack_text") or "")
                if fmt == "txt":
                    body = pack_text.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Disposition", f'attachment; filename="{pid}_news_pack.txt"')
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "profile_id": pid,
                        "pack_text": pack_text,
                        "export_path": ndata.get("last_export_path", ""),
                    },
                )
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if parsed.path in ("/", "/index.html"):
            index_file = UI_DIR / "index.html"
            if not index_file.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "ui/index.html not found")
                return
            content = index_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            data = self._read_json_body()

            if parsed.path == "/api/pick-folder":
                current_path = str(data.get("current_path", "")).strip()
                title = str(data.get("title", "Select Folder")).strip() or "Select Folder"
                chosen = pick_folder_dialog(current_path, title)
                self._send_json(HTTPStatus.OK, {"ok": True, "path": chosen})
                return

            if parsed.path == "/api/pick-files":
                current_path = str(data.get("current_path", "")).strip()
                title = str(data.get("title", "Select Viral Video Clips")).strip() or "Select Viral Video Clips"
                files = pick_files_dialog(current_path, title)
                self._send_json(HTTPStatus.OK, {"ok": True, "files": files})
                return

            if parsed.path == "/api/viral/preview":
                files = data.get("files") or []
                first_publish_now = bool(data.get("first_publish_now", True))
                clips_per_day = int(data.get("clips_per_day", 2) or 2)
                slot_times = _parse_slots(data.get("slot_times")) or ["11:30", "21:30"]
                items = compute_viral_schedule(
                    [str(f) for f in files if str(f).strip()],
                    first_publish_now=first_publish_now,
                    clips_per_day=clips_per_day,
                    slot_times=slot_times,
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "items": items})
                return

            if parsed.path == "/api/viral/run":
                files = [str(f).strip() for f in (data.get("files") or []) if str(f).strip()]
                if not files:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Select at least one viral video clip."})
                    return

                existing_files = [f for f in files if Path(f).expanduser().is_file()]
                if not existing_files:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "None of the selected video files exist on disk."})
                    return

                yt_ids = [str(c).strip() for c in (data.get("youtube_channel_ids") or []) if str(c).strip()]
                ig_ids = [str(a).strip() for a in (data.get("instagram_account_ids") or []) if str(a).strip()]
                if not yt_ids and not ig_ids:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Select at least one YouTube channel or Instagram account."})
                    return

                yt_cfg = load_config()
                meta_cfg = load_meta_config()
                for cid in yt_ids:
                    if cid not in yt_cfg.get("channels", {}):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown YouTube channel '{cid}'."})
                        return
                for aid in ig_ids:
                    if aid not in meta_cfg.get("accounts", {}):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown Instagram account '{aid}'."})
                        return

                first_publish_now = bool(data.get("first_publish_now", True))
                clips_per_day = int(data.get("clips_per_day", 2) or 2)
                slot_times = _parse_slots(data.get("slot_times")) or ["11:30", "21:30"]
                schedule_items = compute_viral_schedule(
                    existing_files,
                    first_publish_now=first_publish_now,
                    clips_per_day=clips_per_day,
                    slot_times=slot_times,
                )

                manifest_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                targets = [f"youtube:{cid}" for cid in yt_ids] + [f"instagram:{aid}" for aid in ig_ids]
                manifest_path = LOG_DIR / f"viral_manifest_{manifest_id}.json"
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                with manifest_path.open("w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "manifest_id": manifest_id,
                            "created_at": datetime.now().isoformat(timespec="seconds"),
                            "targets": targets,
                            "items": schedule_items,
                        },
                        f,
                        indent=2,
                    )

                launched: list[str] = []
                skipped: list[str] = []

                for cid in yt_ids:
                    ok, existing = run_background_subprocess(
                        f"youtube:{cid}",
                        f"Viral Upload ({len(schedule_items)} clips)...",
                        "studio_uploader.py",
                        ["--run-now", "--channel", cid, "--viral-manifest", str(manifest_path)],
                        done_message=f"Viral YouTube upload finished ({len(schedule_items)} clips).",
                    )
                    if ok:
                        launched.append(f"YT:{yt_cfg['channels'][cid].get('name', cid)}")
                    else:
                        skipped.append(f"YT {cid}: {existing}")

                for aid in ig_ids:
                    ok, existing = run_background_subprocess(
                        f"instagram:{aid}",
                        f"Viral Reels ({len(schedule_items)} clips)...",
                        "meta_uploader.py",
                        ["--run-now", "--account", aid, "--viral-manifest", str(manifest_path)],
                        done_message=f"Viral Instagram upload finished ({len(schedule_items)} clips).",
                        log_filename="meta_uploader.log",
                    )
                    if ok:
                        launched.append(f"IG:{meta_cfg['accounts'][aid].get('name', aid)}")
                    else:
                        skipped.append(f"IG {aid}: {existing}")

                if not launched:
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {"error": f"Could not start viral upload — targets busy: {'; '.join(skipped)}"},
                    )
                    return

                msg = f"Started Viral Upload ({len(schedule_items)} clip(s)) for {', '.join(launched)}."
                if skipped:
                    msg += f" Skipped busy: {'; '.join(skipped)}"
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg, "items": schedule_items})
                return

            if parsed.path == "/api/shared/enable":
                folder = str(data.get("video_folder", "")).strip()
                if not folder:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "video_folder is required"})
                    return
                target = normalize_folder(folder)
                yt_cfg = load_config()
                meta_cfg = load_meta_config()
                updated: list[str] = []

                for cid, cfg in yt_cfg.get("channels", {}).items():
                    vf = str(cfg.get("video_folder", "")).strip()
                    if vf and normalize_folder(vf) == target and cfg.get("after_upload") != "shared_delete":
                        cfg["after_upload"] = "shared_delete"
                        updated.append(f"YouTube:{cfg.get('name', cid)}")

                for aid, cfg in meta_cfg.get("accounts", {}).items():
                    vf = str(cfg.get("video_folder", "")).strip()
                    if vf and normalize_folder(vf) == target and cfg.get("after_upload") != "shared_delete":
                        cfg["after_upload"] = "shared_delete"
                        updated.append(f"Instagram:{cfg.get('name', aid)}")

                save_config(yt_cfg)
                save_meta_config(meta_cfg)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "message": f"Enabled Shared Delete across: {', '.join(updated) or 'all matching profiles'}",
                    },
                )
                return

            if parsed.path == "/api/channel/save":
                cid = str(data["channel_id"]).strip()
                config = load_config()
                if cid not in config["channels"]:
                    config["channels"][cid] = {
                        "name": cid,
                        "video_folder": str(BASE_DIR / "videos" / cid),
                        "thumbnail_folder": "",
                        "profile_dir": str(BASE_DIR / "profiles" / cid),
                        "quantity_per_run": 70,
                        "schedule_time": "18:00",
                        "visibility": "schedule",
                        "publish_start_date": "2026-12-02",
                        "publish_slots": ["15:00", "18:00"],
                        "schedule_slot_index": 0,
                        "made_for_kids": False,
                        "default_description": "",
                        "after_upload": "delete",
                        "sort_order": "oldest_first",
                    }
                cfg = config["channels"][cid]
                for key in (
                    "name",
                    "video_folder",
                    "thumbnail_folder",
                    "profile_dir",
                    "schedule_time",
                    "visibility",
                    "publish_start_date",
                    "after_upload",
                    "default_description",
                    "sort_order",
                    "date_format",
                    "time_format",
                ):
                    if key in data:
                        cfg[key] = str(data[key]).strip()
                if "publish_slots" in data:
                    cfg["publish_slots"] = _parse_slots(data["publish_slots"])
                if "schedule_slot_index" in data:
                    cfg["schedule_slot_index"] = max(0, int(data["schedule_slot_index"]))
                if "quantity_per_run" in data:
                    cfg["quantity_per_run"] = max(1, int(data["quantity_per_run"]))
                if "made_for_kids" in data:
                    cfg["made_for_kids"] = bool(data["made_for_kids"])
                if "headless" in data:
                    cfg["headless"] = bool(data["headless"])
                if "batch_size" in data:
                    config["batch_size"] = max(1, int(data["batch_size"]))

                Path(cfg["video_folder"]).expanduser().mkdir(parents=True, exist_ok=True)
                save_config(config)

                if plist_path_for(cid).exists():
                    install_schedules([cid], config, LOGGER)

                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Saved YouTube channel {cid}."})
                return

            if parsed.path == "/api/channel/action":
                cid = str(data.get("channel_id", "")).strip()
                action = str(data.get("action", "")).strip()
                config = load_config()

                if action == "run_all":
                    started_any = False
                    for ch_id in config["channels"]:
                        ok, _ = run_background_subprocess(
                            f"youtube:{ch_id}",
                            "Uploading batch...",
                            "studio_uploader.py",
                            ["--run-now", "--channel", ch_id],
                        )
                        started_any = started_any or ok
                    if not started_any:
                        self._send_json(HTTPStatus.CONFLICT, {"error": "All YouTube channels already have active tasks running."})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": "Started upload for all YouTube channels."})
                    return

                if cid not in config["channels"]:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown channel '{cid}'"})
                    return

                job_key = f"youtube:{cid}"
                if action == "login":
                    cfg = config["channels"][cid]
                    ok, existing = open_login_browser(
                        job_key,
                        cfg["profile_dir"],
                        config.get("browser_channel", "chrome"),
                        "https://studio.youtube.com",
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{cid} is busy: {existing}"})
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "message": f"Chrome opened for {cid}. Sign in, then close that Chrome window."},
                    )
                elif action == "run_now":
                    ok, existing = run_background_subprocess(
                        job_key,
                        "Uploading...",
                        "studio_uploader.py",
                        ["--run-now", "--channel", cid],
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{cid} is busy: {existing}"})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Started YouTube upload for {cid}."})
                elif action == "dry_run":
                    res = subprocess.run(
                        [sys.executable, str(BASE_DIR / "studio_uploader.py"), "--dry-run", "--channel", cid],
                        cwd=str(BASE_DIR),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "output": (res.stdout + "\n" + res.stderr).strip()},
                    )
                elif action == "install_schedule":
                    install_schedules([cid], config, LOGGER)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "message": f"Daily YouTube schedule installed for {cid} at {config['channels'][cid]['schedule_time']}."},
                    )
                elif action == "uninstall_schedule":
                    uninstall_schedules([cid], LOGGER)
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"YouTube schedule removed for {cid}."})
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown action '{action}'"})
                return

            if parsed.path == "/api/meta/save":
                aid = str(data["account_id"]).strip()
                config = load_meta_config()
                if aid not in config["accounts"]:
                    config["accounts"][aid] = {
                        "name": aid,
                        "meta_business_url": DEFAULT_META_URL,
                        "video_folder": str(BASE_DIR / "videos" / aid),
                        "thumbnail_folder": "",
                        "image_watch_folder": "",
                        "reel_duration_seconds": 8,
                        "delete_source_images": True,
                        "profile_dir": str(BASE_DIR / "profiles" / aid),
                        "post_to": "instagram",
                        "share_to_feed": True,
                        "visibility": "schedule",
                        "publish_start_date": "2026-12-02",
                        "publish_slots": ["10:00", "13:00", "16:00", "19:00", "22:00"],
                        "schedule_slot_index": 0,
                        "max_days_ahead": 28,
                        "quantity_per_run": 50,
                        "schedule_time": "18:30",
                        "default_description": "",
                        "after_upload": "shared_delete",
                        "sort_order": "oldest_first",
                    }
                cfg = config["accounts"][aid]
                for key in (
                    "name",
                    "meta_business_url",
                    "video_folder",
                    "thumbnail_folder",
                    "image_watch_folder",
                    "profile_dir",
                    "post_to",
                    "visibility",
                    "publish_start_date",
                    "schedule_time",
                    "after_upload",
                    "default_description",
                    "sort_order",
                ):
                    if key in data:
                        cfg[key] = str(data[key]).strip()
                if "reel_duration_seconds" in data:
                    cfg["reel_duration_seconds"] = max(3, min(30, float(data["reel_duration_seconds"])))
                if "delete_source_images" in data:
                    cfg["delete_source_images"] = bool(data["delete_source_images"])
                if "publish_slots" in data:
                    cfg["publish_slots"] = _parse_slots(data["publish_slots"])
                if "schedule_slot_index" in data:
                    cfg["schedule_slot_index"] = max(0, int(data["schedule_slot_index"]))
                if "max_days_ahead" in data:
                    cfg["max_days_ahead"] = max(1, min(29, int(data["max_days_ahead"])))
                if "quantity_per_run" in data:
                    cfg["quantity_per_run"] = max(1, int(data["quantity_per_run"]))
                if "share_to_feed" in data:
                    cfg["share_to_feed"] = bool(data["share_to_feed"])
                if "headless" in data:
                    cfg["headless"] = bool(data["headless"])
                if "batch_size" in data:
                    config["batch_size"] = max(1, int(data["batch_size"]))

                Path(cfg["video_folder"]).expanduser().mkdir(parents=True, exist_ok=True)
                if str(cfg.get("image_watch_folder") or "").strip():
                    Path(cfg["image_watch_folder"]).expanduser().mkdir(parents=True, exist_ok=True)
                save_meta_config(config)

                if meta_plist_path_for(aid).exists():
                    install_meta_schedules([aid], config, LOGGER)

                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Saved Instagram/Meta account {aid}."})
                return

            if parsed.path == "/api/meta/action":
                aid = str(data.get("account_id", "")).strip()
                action = str(data.get("action", "")).strip()
                config = load_meta_config()

                if action == "run_all":
                    started_any = False
                    for acc_id in config["accounts"]:
                        ok, _ = run_background_subprocess(
                            f"instagram:{acc_id}",
                            "Scheduling Reels...",
                            "meta_uploader.py",
                            ["--run-now", "--account", acc_id],
                        )
                        started_any = started_any or ok
                    if not started_any:
                        self._send_json(HTTPStatus.CONFLICT, {"error": "All Instagram/Meta accounts already have active tasks running."})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": "Started Reels scheduling for all Meta accounts."})
                    return

                if aid not in config["accounts"]:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown Meta account '{aid}'"})
                    return

                job_key = f"instagram:{aid}"
                if action == "login":
                    cfg = config["accounts"][aid]
                    ok, existing = open_login_browser(
                        job_key,
                        cfg["profile_dir"],
                        config.get("browser_channel", "chrome"),
                        str(cfg.get("meta_business_url") or DEFAULT_META_URL),
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{aid} is busy: {existing}"})
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "message": f"Chrome opened for {aid}. Sign into Meta Business Suite, then close Chrome."},
                    )
                elif action == "run_now":
                    ok, existing = run_background_subprocess(
                        job_key,
                        "Scheduling Reels...",
                        "meta_uploader.py",
                        ["--run-now", "--account", aid],
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{aid} is busy: {existing}"})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Started Meta Reels upload for {aid}."})
                elif action == "dry_run":
                    res = subprocess.run(
                        [sys.executable, str(BASE_DIR / "meta_uploader.py"), "--dry-run", "--account", aid],
                        cwd=str(BASE_DIR),
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "output": (res.stdout + "\n" + res.stderr).strip()},
                    )
                elif action == "install_schedule":
                    install_meta_schedules([aid], config, LOGGER)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "message": f"Daily Meta replenish installed for {aid} at {config['accounts'][aid]['schedule_time']}."},
                    )
                elif action == "uninstall_schedule":
                    uninstall_meta_schedules([aid], LOGGER)
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Meta schedule removed for {aid}."})
                elif action == "convert_images":
                    cfg = config["accounts"][aid]
                    watch_folder = str(cfg.get("image_watch_folder") or "").strip()
                    if not watch_folder:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Set Canva Images Watch Folder first."})
                        return
                    conv_res = convert_images_in_folder(
                        watch_folder,
                        cfg["video_folder"],
                        duration_seconds=float(cfg.get("reel_duration_seconds", 8)),
                        delete_source=bool(cfg.get("delete_source_images", True)),
                        logger=LOGGER,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "message": f"Converted {conv_res['converted_count']} image(s) into {float(cfg.get('reel_duration_seconds', 8)):.0f}s Reels MP4s.",
                            **conv_res,
                        },
                    )
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown action '{action}'"})
                return

            if parsed.path == "/api/idea/save":
                pid = str(data["profile_id"]).strip()
                cfg = load_idea_config()
                profiles = cfg.setdefault("profiles", {})
                if pid not in profiles:
                    profiles[pid] = {
                        "name": pid,
                        "niche_notes": "",
                        "profile_dir": str(BASE_DIR / "profiles" / pid),
                        "output_folder": _default_output_folder(pid, str(data.get("name") or pid)),
                        "custom_prompt": "",
                        "gem_url": "",
                        "min_duration_minutes": 23,
                        "max_results_per_run": 24,
                        "scrape_home": True,
                        "scrape_subscriptions": True,
                        "scrape_search": True,
                        "fetch_transcripts": True,
                        "keywords": [],
                    }
                pcfg = profiles[pid]
                for key in ("name", "niche_notes", "profile_dir", "output_folder", "custom_prompt", "gem_url"):
                    if key in data:
                        pcfg[key] = str(data[key]).strip() if key != "custom_prompt" else str(data[key])
                if not str(pcfg.get("output_folder") or "").strip():
                    pcfg["output_folder"] = _default_output_folder(pid, pcfg.get("name", pid))
                if "min_duration_minutes" in data:
                    pcfg["min_duration_minutes"] = max(1, int(data["min_duration_minutes"]))
                if "max_results_per_run" in data:
                    pcfg["max_results_per_run"] = max(1, min(80, int(data["max_results_per_run"])))
                for bool_key in ("scrape_home", "scrape_subscriptions", "scrape_search", "fetch_transcripts", "install_schedule_on_run"):
                    if bool_key in data:
                        pcfg[bool_key] = bool(data[bool_key])
                if "target_youtube_channels" in data and isinstance(data["target_youtube_channels"], list):
                    pcfg["target_youtube_channels"] = [str(x).strip() for x in data["target_youtube_channels"] if str(x).strip()]
                if "target_meta_accounts" in data and isinstance(data["target_meta_accounts"], list):
                    pcfg["target_meta_accounts"] = [str(x).strip() for x in data["target_meta_accounts"] if str(x).strip()]
                if "keywords" in data:
                    pcfg["keywords"] = _parse_keywords(data["keywords"])

                Path(pcfg["profile_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
                Path(pcfg["output_folder"]).expanduser().mkdir(parents=True, exist_ok=True)
                save_idea_config(cfg)
                sync_queues_with_idea_profiles()
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Saved channel profile {pcfg.get('name', pid)}."})
                return

            if parsed.path == "/api/idea/delete":
                pid = str(data.get("profile_id", "")).strip()
                cfg = load_idea_config()
                profiles = cfg.get("profiles", {})
                if pid not in profiles:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown idea profile '{pid}'"})
                    return
                if len(profiles) <= 1:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Cannot delete the last remaining channel profile."})
                    return
                removed_name = profiles[pid].get("name", pid)
                profiles.pop(pid, None)
                save_idea_config(cfg)
                delete_channel_queue(pid)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Deleted channel '{removed_name}' and its routed queue."})
                return

            if parsed.path == "/api/idea/queue":
                pid = str(data.get("profile_id", "")).strip()
                action = str(data.get("action", "")).strip()
                cfg = load_idea_config()
                if pid not in cfg.get("profiles", {}):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown channel profile '{pid}'"})
                    return

                if action == "generate_gemini":
                    vids = data.get("video_ids") or []
                    gem_pid = str(data.get("gemini_profile_id") or "").strip()
                    cmd_args = ["--generate", "--profile", pid]
                    if isinstance(vids, list) and vids:
                        cmd_args.extend(["--videos", ",".join(str(v).strip() for v in vids if str(v).strip())])
                    if gem_pid:
                        cmd_args.extend(["--gemini-profile", gem_pid])
                    ok, existing = run_background_subprocess(
                        f"gemini:{pid}",
                        "Generating Timestamps in Chrome...",
                        "gemini_timestamps.py",
                        cmd_args,
                        done_message="Claude timestamp generation finished.",
                        log_filename="gemini_timestamps.log",
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{pid} Claude job busy: {existing}"})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Started Claude Chrome timestamp generation for {cfg['profiles'][pid].get('name', pid)}."})
                    return

                if action == "upsert":
                    vid = str(data.get("video_id") or "").strip()
                    url = str(data.get("url") or "").strip()
                    title = str(data.get("title") or "").strip()
                    ts_text = str(data.get("timestamps") or "").strip()
                    if not url or not ts_text:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "YouTube URL and timestamps are required."})
                        return
                    clean_ts, cnt = extract_clean_timestamp_lines(ts_text)
                    final_ts = clean_ts if clean_ts else ts_text
                    if cnt == 0:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "No valid HH:MM:SS - HH:MM:SS timestamps found."})
                        return
                    upsert_channel_queue_item(
                        profile_id=pid,
                        video_id=vid,
                        url=url,
                        title=title or url,
                        timestamps=final_ts,
                        generated_by="manual",
                        status="ready",
                    )
                    if vid:
                        _update_idea_item_timestamps(pid, vid, timestamps_text=final_ts, status="done", generated_by="manual")
                    self._send_json(HTTPStatus.OK, {"ok": True, "clip_count": cnt, "message": f"Saved {cnt} clip(s) to channel queue."})
                    return

                if action == "delete_item":
                    vid = str(data.get("video_id") or "").strip() or None
                    idx = data.get("index")
                    idx_int = int(idx) if idx is not None else None
                    res = delete_channel_queue_item(pid, video_id=vid, index=idx_int)
                    self._send_json(HTTPStatus.OK, {**res, "message": "Removed item from channel queue."})
                    return

                if action == "clear_queue":
                    res = clear_channel_queue(pid)
                    self._send_json(HTTPStatus.OK, {**res, "message": f"Deleted {res['removed']} item(s) from channel queue."})
                    return

                if action == "update_settings":
                    sub_per = data.get("subfolder_per_video")
                    out_dir = data.get("output_folder")
                    res = update_channel_queue_settings(
                        pid,
                        subfolder_per_video=bool(sub_per) if sub_per is not None else None,
                        output_folder=str(out_dir) if out_dir is not None else None,
                    )
                    if out_dir:
                        cfg["profiles"][pid]["output_folder"] = str(out_dir).strip()
                        save_idea_config(cfg)
                    self._send_json(HTTPStatus.OK, {**res, "message": "Updated channel queue settings."})
                    return

                if action == "push_mycliper":
                    res = push_channel_queue_to_mycliper(pid)
                    launch_mycliper_ui(profile_id=pid, ask_adjust=True, from_pipeline=True)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            **res,
                            "message": f"Synced {res['item_count']} video(s) for '{res['channel_name']}' and opened MyCliper UI!",
                        },
                    )
                    return

                if action == "run_pipeline":
                    vids = data.get("video_ids") or []
                    gem_pid = str(data.get("gemini_profile_id") or "").strip()
                    no_gemini = bool(data.get("no_gemini", False))
                    install_sched = bool(data.get("install_schedule", False))
                    skip_upload = bool(data.get("skip_upload", False))
                    auto_pilot = bool(data.get("auto_pilot", False))
                    cmd_args = ["--profile", pid]
                    if isinstance(vids, list) and vids:
                        cmd_args.extend(["--videos", ",".join(str(v).strip() for v in vids if str(v).strip())])
                    if gem_pid:
                        cmd_args.extend(["--gemini-profile", gem_pid])
                    if no_gemini:
                        cmd_args.append("--no-gemini")
                    if install_sched:
                        cmd_args.append("--install-schedule")
                    if skip_upload:
                        cmd_args.append("--skip-upload")
                    if auto_pilot:
                        cmd_args.append("--auto-pilot")
                    mode_label = "Auto Pilot Pipeline" if auto_pilot else "Full Pipeline"
                    ok, existing = run_in_local_terminal(
                        f"pipeline:{pid}",
                        f"Running {mode_label} in Terminal (Claude → Clipper → Uploader)...",
                        "pipeline_runner.py",
                        cmd_args,
                        done_message=f"{mode_label} finished for {cfg['profiles'][pid].get('name', pid)}.",
                        log_filename="pipeline_runner.log",
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{pid} pipeline is already running: {existing}"})
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "message": f"Started {mode_label} for {cfg['profiles'][pid].get('name', pid)} in local Terminal! Safe to leave or close this webpage.",
                        },
                    )
                    return

                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown queue action '{action}'"})
                return

            if parsed.path == "/api/gemini/save":
                gid = str(data.get("profile_id") or "").strip()
                cfg = load_gemini_config()
                if "delay_between_videos_sec" in data:
                    cfg["delay_between_videos_sec"] = max(5, min(180, int(data["delay_between_videos_sec"])))
                if gid:
                    profiles = cfg.setdefault("profiles", {})
                    if gid not in profiles:
                        profiles[gid] = {
                            "name": gid,
                            "tier": "free",
                            "enabled": True,
                            "priority": len(profiles) + 1,
                            "preferred_model": "auto",
                            "gem_url": "",
                            "profile_dir": str(BASE_DIR / "profiles" / gid),
                            "cooldown_until": None,
                            "last_used_at": None,
                            "requests_today": 0,
                            "requests_date": "",
                        }
                    gcfg = profiles[gid]
                    for key in ("name", "tier", "preferred_model", "gem_url", "profile_dir"):
                        if key in data:
                            gcfg[key] = str(data[key]).strip()
                    if "enabled" in data:
                        gcfg["enabled"] = bool(data["enabled"])
                    if "headless" in data:
                        gcfg["headless"] = bool(data["headless"])
                    if "priority" in data:
                        gcfg["priority"] = max(1, int(data["priority"]))
                    Path(gcfg["profile_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
                save_gemini_config(cfg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Saved Claude Chrome profile {gid or 'settings'}."})
                return

            if parsed.path == "/api/gemini/delete":
                gid = str(data.get("profile_id") or "").strip()
                cfg = load_gemini_config()
                profiles = cfg.get("profiles", {})
                if gid not in profiles:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown Gemini profile '{gid}'"})
                    return
                if len(profiles) <= 1:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Cannot delete the last remaining Gemini profile."})
                    return
                profiles.pop(gid, None)
                save_gemini_config(cfg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Deleted Claude profile {gid}."})
                return

            if parsed.path == "/api/gemini/action":
                gid = str(data.get("profile_id") or "").strip()
                action = str(data.get("action") or "").strip()
                cfg = load_gemini_config()
                gcfg = cfg.get("profiles", {}).get(gid)
                if not gcfg:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown Gemini profile '{gid}'"})
                    return
                if action == "login":
                    start_url = str(gcfg.get("gem_url") or "").strip() or "https://claude.ai/new"
                    ok, existing = open_login_browser(
                        f"gemini_login:{gid}",
                        gcfg["profile_dir"],
                        cfg.get("browser_channel", "chrome"),
                        start_url,
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{gid} is busy: {existing}"})
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "message": f"Chrome opened for {gcfg.get('name', gid)}. Sign into your Claude account, then close Chrome.",
                        },
                    )
                    return
                if action == "clear_cooldown":
                    clear_gemini_profile_cooldown(gid)
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Cleared cooldown for {gcfg.get('name', gid)}."})
                    return
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown Gemini action '{action}'"})
                return

            if parsed.path == "/api/idea/action":
                pid = str(data.get("profile_id", "")).strip()
                action = str(data.get("action", "")).strip()
                cfg = load_idea_config()
                profiles = cfg.get("profiles", {})

                if action == "scrape_all":
                    started = False
                    for item_pid in profiles:
                        ok, _ = run_background_subprocess(
                            f"extract_youtube:{item_pid}",
                            "Scraping YouTube...",
                            "idea_scraper.py",
                            ["--scrape", "--profile", item_pid],
                            done_message="Scrape finished.",
                            log_filename="idea_scraper.log",
                        )
                        started = started or ok
                    if not started:
                        self._send_json(HTTPStatus.CONFLICT, {"error": "All Idea Extractor profiles are already busy."})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": "Started YouTube extraction for all scraper profiles."})
                    return

                if pid not in profiles:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown idea profile '{pid}'"})
                    return

                job_key = f"extract_youtube:{pid}"
                pcfg = profiles[pid]
                if action == "login":
                    ok, existing = open_login_browser(
                        job_key,
                        pcfg["profile_dir"],
                        cfg.get("browser_channel", "chrome"),
                        "https://www.youtube.com",
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{pid} is busy: {existing}"})
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "message": f"Chrome opened for {pcfg.get('name', pid)}. Sign in, subscribe & like niche channels, then close Chrome.",
                        },
                    )
                elif action == "scrape_now":
                    ok, existing = run_background_subprocess(
                        job_key,
                        "Scraping YouTube...",
                        "idea_scraper.py",
                        ["--scrape", "--profile", pid],
                        done_message="Scrape finished.",
                        log_filename="idea_scraper.log",
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{pid} is busy: {existing}"})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Started YouTube scrape for {pcfg.get('name', pid)}."})
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown idea action '{action}'"})
                return

            if parsed.path == "/api/idea/item":
                pid = str(data.get("profile_id", "")).strip()
                vid = str(data.get("video_id", "")).strip()
                action = str(data.get("action", "")).strip()
                res = set_item_status(pid, vid, action)
                self._send_json(HTTPStatus.OK, res)
                return

            if parsed.path == "/api/idea/clear":
                pid = str(data.get("profile_id", "")).strip()
                scope = str(data.get("scope", "unattended")).strip()
                res = clear_profile_items(pid, scope)
                self._send_json(
                    HTTPStatus.OK,
                    {**res, "message": f"Cleared {res['removed']} item(s) ({scope}). Chrome profile stays untouched."},
                )
                return

            if parsed.path == "/api/idea/extract_url":
                pid = str(data.get("profile_id", "")).strip()
                url_or_id = str(data.get("url", "")).strip()
                cfg = load_idea_config()
                if pid not in cfg.get("profiles", {}):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown idea profile '{pid}'"})
                    return
                if not url_or_id or not extract_video_id(url_or_id):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Please paste a valid YouTube video link or 11-character video ID."})
                    return
                res = extract_and_approve_url(pid, url_or_id)
                item = res["item"]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "video_id": item["video_id"],
                        "title": item["title"],
                        "has_transcript": item.get("has_transcript", False),
                        "item": _lightweight_idea_item(item),
                        "message": f"Extracted & added to Approved Safe: {item['title']}",
                    },
                )
                return

            if parsed.path == "/api/idea/search_youtube":
                query = str(data.get("query", "")).strip()
                max_results = int(data.get("max_results") or 8)
                if not query:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Search query cannot be empty."})
                    return
                results = search_youtube_videos(query, max_results=max_results)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "query": query,
                        "results": results,
                        "message": f"Found {len(results)} video(s) for '{query}'.",
                    },
                )
                return

            if parsed.path == "/api/news/save":
                pid = str(data["profile_id"]).strip()
                cfg = load_news_config()
                profiles = cfg.setdefault("profiles", {})
                if pid not in profiles:
                    profiles[pid] = {
                        "name": pid,
                        "language": "en",
                        "niche_notes": "",
                        "profile_dir": str(BASE_DIR / "profiles" / pid),
                        "export_folder": "/Users/hariomsingh/Desktop/IGnews automator/extracted_news",
                        "top_count": 12,
                        "schedule_time": "07:00",
                        "auto_export_file": True,
                        "scrape_websites": True,
                        "scrape_chrome_social": True,
                        "email_enabled": False,
                        "email_method": "apple_mail",
                        "email_to": "",
                        "gmail_sender": "",
                        "gmail_app_password": "",
                        "websites": [],
                        "social_urls": ["https://x.com/explore/tabs/news", "https://x.com/home"],
                    }
                pcfg = profiles[pid]
                for key in (
                    "name",
                    "language",
                    "niche_notes",
                    "profile_dir",
                    "export_folder",
                    "schedule_time",
                    "email_method",
                    "email_to",
                    "gmail_sender",
                ):
                    if key in data:
                        pcfg[key] = str(data[key]).strip()
                if "gmail_app_password" in data and str(data["gmail_app_password"]).strip():
                    pcfg["gmail_app_password"] = str(data["gmail_app_password"]).strip()
                if "top_count" in data:
                    pcfg["top_count"] = max(5, min(40, int(data["top_count"])))
                for bool_key in ("auto_export_file", "scrape_websites", "scrape_chrome_social", "email_enabled"):
                    if bool_key in data:
                        pcfg[bool_key] = bool(data[bool_key])
                if "websites" in data:
                    pcfg["websites"] = _parse_news_websites(data["websites"])
                if "social_urls" in data:
                    pcfg["social_urls"] = _parse_line_urls(data["social_urls"])

                Path(pcfg["profile_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
                if str(pcfg.get("export_folder") or "").strip():
                    Path(pcfg["export_folder"]).expanduser().mkdir(parents=True, exist_ok=True)
                save_news_config(cfg)

                if plist_path_for_news(pid).exists():
                    install_news_schedules([pid], cfg, setup_news_logging())

                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Saved news profile {pcfg.get('name', pid)}."})
                return

            if parsed.path == "/api/news/action":
                pid = str(data.get("profile_id", "")).strip()
                action = str(data.get("action", "")).strip()
                cfg = load_news_config()
                profiles = cfg.get("profiles", {})
                nlog = setup_news_logging()

                if action == "scrape_all":
                    started = False
                    for item_pid in profiles:
                        ok, _ = run_background_subprocess(
                            f"extract_news:{item_pid}",
                            "Scraping News...",
                            "news_scraper.py",
                            ["--scrape", "--profile", item_pid],
                            done_message="News scrape finished.",
                            log_filename="news_scraper.log",
                        )
                        started = started or ok
                    if not started:
                        self._send_json(HTTPStatus.CONFLICT, {"error": "All News profiles are already busy."})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": "Started daily News scrape for all profiles."})
                    return

                if pid not in profiles:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown news profile '{pid}'"})
                    return

                job_key = f"extract_news:{pid}"
                pcfg = profiles[pid]
                if action == "login":
                    start_url = (pcfg.get("social_urls") or ["https://x.com/explore/tabs/news"])[0]
                    ok, existing = open_login_browser(
                        job_key,
                        pcfg["profile_dir"],
                        cfg.get("browser_channel", "chrome"),
                        start_url,
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{pid} is busy: {existing}"})
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "message": f"Chrome opened for {pcfg.get('name', pid)}. Sign into X / news platforms, then close Chrome.",
                        },
                    )
                elif action == "scrape_now":
                    ok, existing = run_background_subprocess(
                        job_key,
                        "Scraping News...",
                        "news_scraper.py",
                        ["--scrape", "--profile", pid],
                        done_message="News scrape finished.",
                        log_filename="news_scraper.log",
                    )
                    if not ok:
                        self._send_json(HTTPStatus.CONFLICT, {"error": f"{pid} is busy: {existing}"})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Started News scrape for {pcfg.get('name', pid)}."})
                elif action == "install_schedule":
                    install_news_schedules([pid], cfg, nlog)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "message": f"Daily autopilot installed for {pcfg.get('name', pid)} at {pcfg.get('schedule_time', '07:00')}."},
                    )
                elif action == "uninstall_schedule":
                    uninstall_news_schedules([pid], nlog)
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Daily news schedule removed for {pid}."})
                elif action == "send_email":
                    ndata = load_news_data(pid)
                    pack_text = str(ndata.get("last_pack_text") or "")
                    if not pack_text:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Scrape news first to generate a daily text pack."})
                        return
                    exp = Path(ndata["last_export_path"]) if ndata.get("last_export_path") else None
                    ok = send_free_email(
                        {**pcfg, "email_enabled": True},
                        f"[AutoHub News] {pcfg.get('name', pid)} — Daily Pack",
                        pack_text,
                        exp,
                        nlog,
                    )
                    if not ok:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Email send failed. Check recipient & Mail/Gmail settings in Profile & Sources."})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Sent daily news text pack to {pcfg.get('email_to')}!"})
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown news action '{action}'"})
                return

            if parsed.path == "/api/news/item":
                pid = str(data.get("profile_id", "")).strip()
                sid = str(data.get("story_id", "")).strip()
                action = str(data.get("action", "")).strip()
                res = set_news_item_status(pid, sid, action)
                self._send_json(HTTPStatus.OK, res)
                return

            if parsed.path == "/api/news/clear":
                pid = str(data.get("profile_id", "")).strip()
                scope = str(data.get("scope", "unattended")).strip()
                res = clear_news_items(pid, scope)
                self._send_json(
                    HTTPStatus.OK,
                    {**res, "message": f"Cleared {res['removed']} news item(s) ({scope}). Chrome profile stays untouched."},
                )
                return

            if parsed.path == "/api/auto-uploader/save":
                updated = save_auto_upload_config(
                    {
                        "enabled": bool(data.get("enabled", True)),
                        "min_files": int(data.get("min_files", 3)),
                        "poll_interval_seconds": int(data.get("poll_interval_seconds", 20)),
                        "youtube_enabled": bool(data.get("youtube_enabled", True)),
                        "instagram_enabled": bool(data.get("instagram_enabled", True)),
                    }
                )
                scan_res = scan_and_trigger_auto_uploads(force=False) if updated["enabled"] else {"triggered": []}
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "auto_uploader": get_auto_uploader_status(),
                        "scan": scan_res,
                        "message": (
                            scan_res.get("message")
                            if updated["enabled"]
                            else "Auto-uploader paused."
                        ),
                    },
                )
                return

            if parsed.path == "/api/auto-uploader/scan":
                force = bool(data.get("force", False))
                res = scan_and_trigger_auto_uploads(force=force)
                self._send_json(
                    HTTPStatus.OK,
                    {**res, "auto_uploader": get_auto_uploader_status()},
                )
                return

            if parsed.path == "/api/live_preview/show_window":
                bot = str(data.get("bot") or "").strip().lower()
                profile_id = str(data.get("profile_id") or "").strip()
                if not bot or not profile_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bot and profile_id are required"})
                    return
                # Check if this profile is already actively running in live previews (even if launched externally)
                active_preview = next(
                    (
                        item for item in list_live_previews()
                        if item.get("bot") == bot
                        and item.get("profile_id") == profile_id
                        and item.get("is_active")
                    ),
                    None,
                )
                if active_preview is not None:
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "busy": True,
                            "message": f"{profile_id} is currently running in Box Mode — showing live preview instead. (Wait for finish or stop run to open editable Chrome window.)",
                        },
                    )
                    return
                if bot == "yt":
                    cfg = load_config()
                    if profile_id not in cfg.get("channels", {}):
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown YouTube channel '{profile_id}'"})
                        return
                    pcfg = cfg["channels"][profile_id]
                    ok, existing = open_login_browser(
                        f"youtube:{profile_id}",
                        pcfg["profile_dir"],
                        cfg.get("browser_channel", "chrome"),
                        "https://studio.youtube.com",
                    )
                elif bot == "meta":
                    cfg = load_meta_config()
                    if profile_id not in cfg.get("accounts", {}):
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown Meta account '{profile_id}'"})
                        return
                    pcfg = cfg["accounts"][profile_id]
                    ok, existing = open_login_browser(
                        f"instagram:{profile_id}",
                        pcfg["profile_dir"],
                        cfg.get("browser_channel", "chrome"),
                        str(pcfg.get("meta_business_url") or DEFAULT_META_URL),
                    )
                elif bot == "gemini":
                    cfg = load_gemini_config()
                    if profile_id not in cfg.get("profiles", {}):
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown Claude profile '{profile_id}'"})
                        return
                    pcfg = cfg["profiles"][profile_id]
                    start_url = str(pcfg.get("gem_url") or "").strip() or "https://claude.ai/new"
                    ok, existing = open_login_browser(
                        f"gemini_login:{profile_id}",
                        pcfg["profile_dir"],
                        cfg.get("browser_channel", "chrome"),
                        start_url,
                    )
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown bot '{bot}'"})
                    return
                if not ok:
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "busy": True,
                            "message": f"{profile_id} is currently running in Box Mode — showing live preview instead. (Wait for finish or stop run to open editable Chrome window.)",
                        },
                    )
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "busy": False, "message": f"Opened Chrome window for {bot}:{profile_id} (login / 2FA)."})
                return

            if parsed.path == "/api/live_preview/clear":
                bot = str(data.get("bot") or "").strip().lower()
                profile_id = str(data.get("profile_id") or "").strip()
                if bot and profile_id:
                    clear_preview(bot, profile_id)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if parsed.path == "/api/live_preview/toggle_box":
                bot = str(data.get("bot") or "").strip().lower()
                profile_id = str(data.get("profile_id") or "").strip()
                headless_val = bool(data.get("headless", True))
                if bot == "yt":
                    cfg = load_config()
                    if profile_id not in cfg.get("channels", {}):
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Channel not found"})
                        return
                    cfg["channels"][profile_id]["headless"] = headless_val
                    save_config(cfg)
                elif bot == "meta":
                    cfg = load_meta_config()
                    if profile_id not in cfg.get("accounts", {}):
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Meta account not found"})
                        return
                    cfg["accounts"][profile_id]["headless"] = headless_val
                    save_meta_config(cfg)
                elif bot == "gemini":
                    cfg = load_gemini_config()
                    if profile_id not in cfg.get("profiles", {}):
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Gemini profile not found"})
                        return
                    cfg["profiles"][profile_id]["headless"] = headless_val
                    save_gemini_config(cfg)
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Unknown bot '{bot}'"})
                    return
                set_preview_headless_meta(bot, profile_id, headless_val)
                label = "Box Mode (Hidden)" if headless_val else "Visible Window Mode"
                self._send_json(HTTPStatus.OK, {"ok": True, "headless": headless_val, "message": f"{bot}:{profile_id} set to {label} (applies to next run)."})
                return

            if parsed.path == "/api/multi-launch/save":
                presets = data.get("targets") or []
                if not isinstance(presets, list):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "targets must be a list"})
                    return
                save_multi_launch_presets(presets)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": "Saved multi-launch path presets."})
                return

            if parsed.path == "/api/multi-launch/run":
                targets = data.get("targets") or []
                if not isinstance(targets, list) or not targets:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "No launch targets provided."})
                    return

                yt_cfg = load_config()
                meta_cfg = load_meta_config()
                launched_clippers: list[str] = []
                launched_yt: list[str] = []
                launched_ig: list[str] = []
                skipped_busy: list[str] = []

                for t in targets:
                    if not isinstance(t, dict):
                        continue
                    raw_path = str(t.get("path") or "").strip()
                    if not raw_path:
                        continue
                    target_path = str(Path(raw_path).expanduser())
                    Path(target_path).mkdir(parents=True, exist_ok=True)
                    label = str(t.get("name") or Path(target_path).name or target_path).strip()

                    if t.get("launch_clipper"):
                        launch_mycliper_ui(
                            profile_id="",
                            ask_adjust=False,
                            from_pipeline=False,
                            output_dir=target_path,
                            instance_name=label,
                        )
                        launched_clippers.append(label)

                    yt_cid = str(t.get("youtube_channel_id") or "").strip()
                    if yt_cid:
                        if yt_cid not in yt_cfg.get("channels", {}):
                            skipped_busy.append(f"Unknown YT channel {yt_cid}")
                        else:
                            ok, existing = run_background_subprocess(
                                f"youtube:{yt_cid}",
                                f"Uploading ({label})...",
                                "studio_uploader.py",
                                ["--run-now", "--channel", yt_cid, "--video-folder", target_path],
                                done_message=f"YouTube upload finished for {label} ({target_path}).",
                            )
                            if ok:
                                launched_yt.append(f"{yt_cid} -> {Path(target_path).name}")
                            else:
                                skipped_busy.append(f"YT {yt_cid}: {existing}")

                    ig_aid = str(t.get("instagram_account_id") or "").strip()
                    if ig_aid:
                        if ig_aid not in meta_cfg.get("accounts", {}):
                            skipped_busy.append(f"Unknown IG account {ig_aid}")
                        else:
                            ok, existing = run_background_subprocess(
                                f"instagram:{ig_aid}",
                                f"Uploading Reels ({label})...",
                                "meta_uploader.py",
                                ["--run-now", "--account", ig_aid, "--video-folder", target_path],
                                done_message=f"Instagram upload finished for {label} ({target_path}).",
                                log_filename="meta_uploader.log",
                            )
                            if ok:
                                launched_ig.append(f"{ig_aid} -> {Path(target_path).name}")
                            else:
                                skipped_busy.append(f"IG {ig_aid}: {existing}")

                parts = []
                if launched_clippers:
                    parts.append(f"Clippers ({len(launched_clippers)}): {', '.join(launched_clippers)}")
                if launched_yt:
                    parts.append(f"YouTube ({len(launched_yt)}): {', '.join(launched_yt)}")
                if launched_ig:
                    parts.append(f"Instagram ({len(launched_ig)}): {', '.join(launched_ig)}")
                if skipped_busy:
                    parts.append(f"Skipped: {'; '.join(skipped_busy)}")

                msg = " | ".join(parts) if parts else "Nothing selected to launch."
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "launched_clippers": launched_clippers,
                        "launched_youtube": launched_yt,
                        "launched_instagram": launched_ig,
                        "skipped": skipped_busy,
                        "message": msg,
                    },
                )
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def main() -> None:
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    pid_file = LOG_DIR / "ui_server.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")

    server = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    threading.Thread(target=_auto_upload_watcher_loop, daemon=True).start()
    url = f"http://{HOST}:{PORT}"
    print(f"Social Automation Hub UI running at {url} (PID {os.getpid()})")
    print("Safe to close Terminal — pipelines run detached in background.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down UI server.")
        server.server_close()
    finally:
        try:
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    main()
