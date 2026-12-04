#!/usr/bin/env python3
"""
Local Web UI Server for Social Automation Hub (YouTube Studio + Meta Business Suite).

Run: python3 ui_server.py
Opens http://127.0.0.1:8765 in your browser.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from idea_scraper import (
    TIER_ORDER,
    clear_profile_items,
    get_item_transcript,
    load_idea_config,
    load_profile_data,
    save_idea_config,
    set_item_status,
)
from image_to_reel import convert_images_in_folder, get_pending_images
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
HOST = "127.0.0.1"
PORT = 8765

LOGGER = setup_logging()
ACTIVE_JOBS: dict[str, str] = {}
LAST_STATUS: dict[str, dict[str, str]] = {}
JOBS_LOCK = threading.Lock()


def read_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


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
    config = load_config()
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
        with JOBS_LOCK:
            running_job = ACTIVE_JOBS.get(job_key)
            last_status = LAST_STATUS.get(job_key)

        idea_out[pid] = {
            **cfg,
            "profile_initialized": profile_dir.exists() and any(profile_dir.iterdir()) if profile_dir.exists() else False,
            "running_job": running_job,
            "last_status": last_status,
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
        "logs": get_tail_logs(),
        "idea_logs": get_tail_logs(filename="idea_scraper.log"),
        "news_logs": get_tail_logs(filename="news_scraper.log"),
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
            proc = subprocess.run(
                [sys.executable, str(BASE_DIR / script_name), *args],
                cwd=str(BASE_DIR),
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
                        "min_duration_minutes": 23,
                        "max_results_per_run": 24,
                        "scrape_home": True,
                        "scrape_subscriptions": True,
                        "scrape_search": True,
                        "fetch_transcripts": True,
                        "keywords": [],
                    }
                pcfg = profiles[pid]
                for key in ("name", "niche_notes", "profile_dir"):
                    if key in data:
                        pcfg[key] = str(data[key]).strip()
                if "min_duration_minutes" in data:
                    pcfg["min_duration_minutes"] = max(1, int(data["min_duration_minutes"]))
                if "max_results_per_run" in data:
                    pcfg["max_results_per_run"] = max(1, min(80, int(data["max_results_per_run"])))
                for bool_key in ("scrape_home", "scrape_subscriptions", "scrape_search", "fetch_transcripts"):
                    if bool_key in data:
                        pcfg[bool_key] = bool(data[bool_key])
                if "keywords" in data:
                    pcfg["keywords"] = _parse_keywords(data["keywords"])

                Path(pcfg["profile_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
                save_idea_config(cfg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Saved idea profile {pcfg.get('name', pid)}."})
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

            self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    url = f"http://{HOST}:{PORT}"
    print(f"Social Automation Hub UI running at {url}")
    print("Press Ctrl+C to stop.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down UI server.")
        server.server_close()


if __name__ == "__main__":
    main()
