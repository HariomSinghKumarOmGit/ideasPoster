#!/usr/bin/env python3
"""
YouTube Multi-Profile Idea Scraper & Transcript Extractor.

Uses dedicated persistent Chrome profiles per domain/niche so each profile
builds its own YouTube algorithm (subscriptions, likes, recommendations)
without touching YouTube Studio upload profiles.

Collects candidates from Home Feed, Subscriptions Feed, and YouTube Search
(>20m filter), enriches metadata/heatmaps/transcripts via yt-dlp without
downloading video files, scores Virality + Shorts Clip Reliability, and
organizes videos into length-based priority tiers.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import html
import json
import logging
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote_plus

import requests

BASE_DIR = Path(__file__).resolve().parent
IDEA_CONFIG_PATH = BASE_DIR / "idea_profiles.json"
IDEA_DATA_DIR = BASE_DIR / "idea_data"
PROFILES_DIR = BASE_DIR / "profiles"
LOG_DIR = BASE_DIR / "logs"

DEFAULT_YT_DLP = shutil.which("yt-dlp") or "/opt/homebrew/bin/yt-dlp"
MYCLIPER_COOKIES_PATH = BASE_DIR.parent.parent / "mycliper" / "cookies.txt"


def _get_yt_dlp_cookie_args() -> list[str]:
    """Return --cookies args when mycliper/cookies.txt exists and is non-empty."""
    if MYCLIPER_COOKIES_PATH.exists() and MYCLIPER_COOKIES_PATH.stat().st_size > 20:
        return ["--cookies", str(MYCLIPER_COOKIES_PATH)]
    return []

TIER_ORDER = {
    "top_notch": 1,
    "premium": 2,
    "high_value": 3,
    "good": 4,
    "decent": 5,
}


def setup_idea_logging() -> logging.Logger:
    """Configure dedicated logger for Idea Scraper."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("idea_scraper")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        fh = logging.FileHandler(LOG_DIR / "idea_scraper.log", encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(fh)
        logger.addHandler(sh)
    return logger


def ensure_default_config() -> dict[str, Any]:
    """Ensure idea_profiles.json and profile folders exist."""
    IDEA_DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    if IDEA_CONFIG_PATH.exists():
        with IDEA_CONFIG_PATH.open("r", encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = {
            "browser_channel": "chrome",
            "headless": False,
            "profiles": {},
        }
    for pid, pcfg in cfg.get("profiles", {}).items():
        raw_dir = pcfg.get("profile_dir")
        local_default = PROFILES_DIR / pid
        if raw_dir and "/Desktop/costome thumbnial/" in str(raw_dir) and not Path(raw_dir).expanduser().exists():
            pdir = local_default
        else:
            pdir = Path(raw_dir or local_default).expanduser()
        pdir.mkdir(parents=True, exist_ok=True)
        pcfg["profile_dir"] = str(pdir)
    return cfg


def load_idea_config() -> dict[str, Any]:
    """Load idea_profiles.json."""
    return ensure_default_config()


def save_idea_config(config: dict[str, Any]) -> None:
    """Persist idea_profiles.json safely."""
    tmp = IDEA_CONFIG_PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    tmp.replace(IDEA_CONFIG_PATH)


@contextmanager
def _data_lock(profile_id: str) -> Iterator[None]:
    IDEA_DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = IDEA_DATA_DIR / f".{profile_id}.lock"
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _data_path(profile_id: str) -> Path:
    return IDEA_DATA_DIR / f"{profile_id}.json"


def _default_profile_data() -> dict[str, Any]:
    return {
        "items": {},
        "dismissed_ids": [],
        "last_scraped_at": None,
        "last_scrape_summary": "",
    }


def load_profile_data(profile_id: str) -> dict[str, Any]:
    """Load stored scraped items and dismissed IDs for a scraper profile."""
    with _data_lock(profile_id):
        path = _data_path(profile_id)
        if not path.exists():
            return _default_profile_data()
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return _default_profile_data()
            data.setdefault("items", {})
            data.setdefault("dismissed_ids", [])
            data.setdefault("last_scraped_at", None)
            data.setdefault("last_scrape_summary", "")
            return data
        except Exception:
            return _default_profile_data()


def _write_profile_data_unlocked(profile_id: str, data: dict[str, Any]) -> None:
    IDEA_DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = _data_path(profile_id)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp.replace(path)


def format_hms(seconds: int | float) -> str:
    """Format seconds into HH:MM:SS."""
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}"


def format_duration_human(seconds: int | float) -> str:
    """Format seconds into readable duration like '10h 42m' or '48m'."""
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}h {mins:02d}m"
    if mins > 0:
        return f"{mins}m {secs:02d}s"
    return f"{secs}s"


def parse_duration_text(text: str) -> int | None:
    """Parse YouTube badge text like '1:42:10' or '34:12' into seconds."""
    if not text:
        return None
    s = re.sub(r"\s+", " ", text).strip()
    # Unwrap concatenated duplicate badges like '1:01:381:01:38'
    if len(s) >= 6 and len(s) % 2 == 0 and s[: len(s) // 2] == s[len(s) // 2 :]:
        s = s[: len(s) // 2]
    # Prefer HH:MM:SS match before MM:SS, and never match partial prefix before ':'
    m = re.search(r"(?<!\d)(\d{1,3}):([0-5]\d):([0-5]\d)(?!\d|:)", s)
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    m2 = re.search(r"(?<!\d|:)(\d{1,3}):([0-5]\d)(?!\d|:)", s)
    if m2:
        return int(m2.group(1)) * 60 + int(m2.group(2))
    return None


def extract_video_id(url_or_href: str) -> str | None:
    """Extract 11-char YouTube video ID from watch URL, short/live path, or bare ID."""
    text = (url_or_href or "").strip()
    if not text:
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    for pattern in (
        r"[?&]v=([A-Za-z0-9_-]{11})",
        r"youtu\.be/([A-Za-z0-9_-]{11})",
        r"youtube\.com/(?:shorts|live|embed|v)/([A-Za-z0-9_-]{11})",
    ):
        m = re.search(pattern, text)
        if m:
            return m.group(1)
    return None


def classify_tier(duration_seconds: int, min_duration_minutes: int) -> dict[str, Any] | None:
    """Classify video duration into priority tiers, or None if below minimum."""
    min_mins = int(min_duration_minutes)
    if min_mins > 0 and duration_seconds < min_mins * 60:
        return None
    if duration_seconds >= 36000:  # 10+ hours
        return {
            "tier": "top_notch",
            "tier_label": "Top Notch",
            "tier_range": "10h+",
            "stars": 6,
            "tier_rank": 1,
        }
    if duration_seconds >= 18000:  # 5 - 10 hours
        return {
            "tier": "premium",
            "tier_label": "Premium",
            "tier_range": "5h – 10h",
            "stars": 5,
            "tier_rank": 2,
        }
    if duration_seconds >= 9000:  # 2.5 - 5 hours
        return {
            "tier": "high_value",
            "tier_label": "High Value",
            "tier_range": "2.5h – 5h",
            "stars": 4,
            "tier_rank": 3,
        }
    if duration_seconds >= 3600:  # 1 - 2.5 hours
        return {
            "tier": "good",
            "tier_label": "Good",
            "tier_range": "1h – 2.5h",
            "stars": 3,
            "tier_rank": 4,
        }
    return {
        "tier": "decent",
        "tier_label": "Decent",
        "tier_range": f"{min_duration_minutes}m – 1h",
        "stars": 2,
        "tier_rank": 5,
    }


def extract_heatmap_peaks(heatmap: list[dict[str, Any]] | None, max_peaks: int = 5) -> list[dict[str, Any]]:
    """Extract top distinct 'Most Replayed' peaks from yt-dlp heatmap segments."""
    if not heatmap:
        return []
    ranked = sorted(
        (h for h in heatmap if isinstance(h, dict) and h.get("value") is not None),
        key=lambda h: float(h.get("value", 0)),
        reverse=True,
    )
    peaks: list[dict[str, Any]] = []
    for seg in ranked:
        start = float(seg.get("start_time", 0))
        end = float(seg.get("end_time", start + 30))
        val = float(seg.get("value", 0))
        if val < 0.15 and peaks:
            continue
        # Avoid overlapping or nearly adjacent segments (< 90s apart)
        if any(abs(start - p["start_sec"]) < 90 for p in peaks):
            continue
        peaks.append(
            {
                "start_sec": int(round(start)),
                "end_sec": int(round(end)),
                "timestamp": format_hms(start),
                "end_timestamp": format_hms(end),
                "score_pct": int(round(min(1.0, max(0.0, val)) * 100)),
            }
        )
        if len(peaks) >= max_peaks:
            break
    return peaks


def compute_virality_and_reliability(
    duration_seconds: int,
    view_count: int,
    subscriber_count: int | None,
    upload_date: str | None,
    heatmap_peaks: list[dict[str, Any]],
    has_transcript: bool,
) -> dict[str, Any]:
    """Compute real-signal Virality Score (0-100) and Shorts Clip Reliability."""
    days_old = 30
    published_label = "Recent"
    if upload_date and len(upload_date) == 8 and upload_date.isdigit():
        try:
            dt = datetime.strptime(upload_date, "%Y%m%d")
            days_old = max(1, (datetime.now() - dt).days)
            if days_old <= 1:
                published_label = "Today"
            elif days_old < 7:
                published_label = f"{days_old}d ago"
            elif days_old < 30:
                published_label = f"{days_old // 7}w ago"
            elif days_old < 365:
                published_label = f"{days_old // 30}mo ago"
            else:
                published_label = f"{days_old // 365}y ago"
        except Exception:
            pass

    views = max(0, int(view_count or 0))
    views_per_day = views / max(1, days_old)

    # 1) Total Views score (0-38 pts)
    views_pts = min(38.0, max(0.0, (math.log10(max(100, views)) - 2.5) * 9.5))

    # 2) Velocity score (0-37 pts)
    vel_pts = min(37.0, max(0.0, math.log10(max(10, views_per_day)) * 7.4))

    # 3) Outlier Ratio vs Subscribers (0-25 pts)
    outlier_ratio = None
    if subscriber_count and subscriber_count > 0:
        outlier_ratio = round(views / subscriber_count, 2)
        outlier_pts = min(25.0, max(0.0, math.log10(max(0.05, outlier_ratio) * 20.0) * 10.5))
    else:
        outlier_pts = min(25.0, (views_pts / 38.0) * 16.0)

    virality_score = int(round(min(100.0, max(5.0, views_pts + vel_pts + outlier_pts))))
    if virality_score >= 80:
        virality_label = "Viral Outlier"
    elif virality_score >= 62:
        virality_label = "High Traction"
    elif virality_score >= 42:
        virality_label = "Solid"
    else:
        virality_label = "Niche / Steady"

    # Clip Reliability for Shorts (0-100)
    if duration_seconds >= 36000:
        len_pts = 45
        est_clips = "40+ clips"
    elif duration_seconds >= 18000:
        len_pts = 41
        est_clips = "25–40+ clips"
    elif duration_seconds >= 9000:
        len_pts = 35
        est_clips = "12–25 clips"
    elif duration_seconds >= 3600:
        len_pts = 27
        est_clips = "6–14 clips"
    else:
        len_pts = 18
        est_clips = "3–7 clips"

    heat_pts = min(20, len(heatmap_peaks) * 4)
    trans_pts = 15 if has_transcript else 0
    viral_pts = int(round((virality_score / 100.0) * 20))
    reliability_score = min(100, len_pts + heat_pts + trans_pts + viral_pts)

    if reliability_score >= 78:
        clip_reliability = "High"
    elif reliability_score >= 56:
        clip_reliability = "Strong"
    else:
        clip_reliability = "Moderate"

    return {
        "virality_score": virality_score,
        "virality_label": virality_label,
        "views_per_day": int(round(views_per_day)),
        "outlier_ratio": outlier_ratio,
        "published_label": published_label,
        "clip_reliability": clip_reliability,
        "clip_reliability_score": reliability_score,
        "estimated_clips": est_clips,
    }


def pick_best_caption_track(info: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Select ONE best subtitle/caption track (preferring manual, original/hi/en)."""
    subs = info.get("subtitles") or {}
    autos = info.get("automatic_captions") or {}
    orig_lang = str(info.get("language") or "").split("-")[0].lower()

    prefs: list[str] = []
    if orig_lang:
        prefs.extend([f"{orig_lang}-orig", orig_lang])
    for code in ("en-orig", "hi-orig", "en", "hi", "en-IN", "en-US", "en-GB"):
        if code not in prefs:
            prefs.append(code)

    for pool in (subs, autos):
        if not isinstance(pool, dict):
            continue
        for key in prefs:
            tracks = pool.get(key)
            if tracks:
                chosen = next((t for t in tracks if t.get("ext") == "json3"), None) or next(
                    (t for t in tracks if t.get("ext") == "vtt"), None
                )
                if chosen and chosen.get("url"):
                    return key, chosen
        # Fallback to any en*/hi* track in this pool
        for key, tracks in pool.items():
            if key == "live_chat" or not tracks:
                continue
            if key.startswith(("en", "hi")) or (orig_lang and key.startswith(orig_lang)):
                chosen = next((t for t in tracks if t.get("ext") == "json3"), None) or next(
                    (t for t in tracks if t.get("ext") == "vtt"), None
                )
                if chosen and chosen.get("url"):
                    return key, chosen
        # Final fallback: any available caption track in this pool (excluding live_chat)
        for key, tracks in pool.items():
            if key == "live_chat" or not tracks:
                continue
            chosen = next((t for t in tracks if t.get("ext") == "json3"), None) or next(
                (t for t in tracks if t.get("ext") == "vtt"), None
            )
            if chosen and chosen.get("url"):
                return key, chosen
    return None, None


def parse_json3_transcript(payload: dict[str, Any]) -> tuple[str, int]:
    """Convert YouTube json3 caption events into clean [HH:MM:SS] lines."""
    events = payload.get("events") or []
    lines: list[str] = []
    buf_words: list[str] = []
    buf_start_ms: int | None = None
    last_text = ""

    def _flush() -> None:
        nonlocal buf_words, buf_start_ms, last_text
        if not buf_words or buf_start_ms is None:
            buf_words = []
            buf_start_ms = None
            return
        joined = re.sub(r"\s+", " ", " ".join(buf_words)).strip()
        if joined and joined != last_text:
            lines.append(f"[{format_hms(buf_start_ms / 1000.0)}] {joined}")
            last_text = joined
        buf_words = []
        buf_start_ms = None

    for ev in events:
        segs = ev.get("segs")
        if not segs:
            continue
        raw = "".join(str(s.get("utf8", "")) for s in segs)
        clean = html.unescape(raw).replace("\n", " ").strip()
        if not clean:
            continue
        t_ms = int(ev.get("tStartMs", 0))
        if buf_start_ms is None:
            buf_start_ms = t_ms
        buf_words.append(clean)
        char_count = sum(len(w) + 1 for w in buf_words)
        elapsed_ms = t_ms - buf_start_ms
        if elapsed_ms >= 14000 or char_count >= 170 or clean.endswith((".", "?", "!", "।")):
            _flush()
    _flush()
    return "\n".join(lines), len(lines)


def parse_vtt_transcript(vtt_text: str) -> tuple[str, int]:
    """Parse WebVTT captions into clean [HH:MM:SS] lines."""
    lines_out: list[str] = []
    cur_ts = ""
    buf: list[str] = []
    last_line = ""
    ts_re = re.compile(r"^(?:(\d{2}):)?(\d{2}):(\d{2})\.\d+\s+-->")

    for raw_line in vtt_text.splitlines():
        s = raw_line.strip()
        if not s or s.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            if buf and cur_ts:
                text = re.sub(r"<[^>]+>", "", " ".join(buf))
                text = re.sub(r"\s+", " ", html.unescape(text)).strip()
                if text and text != last_line:
                    lines_out.append(f"[{cur_ts}] {text}")
                    last_line = text
                buf = []
            continue
        m = ts_re.match(s)
        if m:
            hrs = int(m.group(1) or 0)
            mins = int(m.group(2))
            secs = int(m.group(3))
            cur_ts = f"{hrs:02d}:{mins:02d}:{secs:02d}"
            continue
        if s.isdigit():
            continue
        buf.append(s)

    if buf and cur_ts:
        text = re.sub(r"<[^>]+>", "", " ".join(buf))
        text = re.sub(r"\s+", " ", html.unescape(text)).strip()
        if text and text != last_line:
            lines_out.append(f"[{cur_ts}] {text}")
    return "\n".join(lines_out), len(lines_out)


def fetch_transcript_from_track(track_info: dict[str, Any] | None) -> tuple[str, int]:
    """Download single caption track text into memory (no video download)."""
    if not track_info or not track_info.get("url"):
        return "", 0
    url = track_info["url"]
    ext = track_info.get("ext", "")
    for attempt in range(4):
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
                timeout=25,
            )
            if resp.status_code == 429 and attempt < 3:
                time.sleep(2.0 * (attempt + 1))
                continue
            if resp.status_code != 200 or not resp.text.strip():
                return "", 0
            if ext == "json3":
                return parse_json3_transcript(resp.json())
            return parse_vtt_transcript(resp.text)
        except Exception:
            if attempt < 3:
                time.sleep(1.0 * (attempt + 1))
    return "", 0


def _fetch_transcript_via_ytdlp_subs(url: str, yt_dlp_path: str) -> tuple[str, str, int]:
    """Fallback: use yt-dlp --write-subs --write-auto-subs to fetch captions when direct URL fails."""
    with tempfile.TemporaryDirectory(prefix="yt_subs_") as tmpdir:
        out_tpl = str(Path(tmpdir) / "%(id)s.%(ext)s")
        cmd = [
            yt_dlp_path,
            "--skip-download",
            "--no-warnings",
            "--no-playlist",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs",
            "en.*,hi.*,en,hi,all",
            "--sub-format",
            "json3/vtt",
            *_get_yt_dlp_cookie_args(),
            "-o",
            out_tpl,
            url,
        ]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=45, check=False)
        except Exception:
            return "", "", 0

        files = sorted(Path(tmpdir).glob("*.json3")) + sorted(Path(tmpdir).glob("*.vtt"))
        for fpath in files:
            try:
                raw = fpath.read_text(encoding="utf-8", errors="ignore")
                if not raw.strip():
                    continue
                if fpath.suffix == ".json3":
                    txt, cnt = parse_json3_transcript(json.loads(raw))
                else:
                    txt, cnt = parse_vtt_transcript(raw)
                if txt and cnt > 0:
                    parts = fpath.stem.split(".")
                    lang = parts[-1] if len(parts) > 1 else ""
                    return txt, lang, cnt
            except Exception:
                continue
    return "", "", 0


def _dismiss_youtube_consent_if_present(page: Any) -> None:
    """Dismiss EU/cookie consent overlays if YouTube displays one."""
    try:
        for label in ("Reject all", "Accept all", "I agree"):
            btn = page.get_by_role("button", name=label).first
            if btn.count() > 0 and btn.is_visible(timeout=800):
                btn.click(timeout=1500)
                page.wait_for_timeout(1200)
                return
    except Exception:
        pass


_EXTRACT_CARDS_JS = r"""
(sourceTag) => {
  const selectors = [
    'ytd-rich-item-renderer',
    'ytd-video-renderer',
    'ytd-grid-video-renderer',
    'yt-lockup-view-model'
  ];
  const nodes = Array.from(document.querySelectorAll(selectors.join(',')));
  const seen = new Set();
  const out = [];

  for (const el of nodes) {
    const link = el.querySelector('a#video-title-link, a#video-title, a.yt-lockup-view-model__content-image, a[href*="/watch?v="]');
    if (!link) continue;
    const href = link.getAttribute('href') || '';
    if (!href.includes('/watch?v=') || href.includes('/shorts/')) continue;
    const m = href.match(/[?&]v=([A-Za-z0-9_-]{11})/);
    if (!m) continue;
    const vid = m[1];
    if (seen.has(vid)) continue;
    seen.add(vid);

    const titleEl = el.querySelector('#video-title, .yt-lockup-metadata-view-model__title, h3 a, h3 span');
    const title = (titleEl?.textContent || link.getAttribute('title') || link.getAttribute('aria-label') || '').trim();

    const chEl = el.querySelector('ytd-channel-name a, #channel-name a, .yt-content-metadata-view-model__metadata-row a, a[href^="/@"], a[href^="/channel/"]');
    const channel = (chEl?.textContent || '').trim();

    const badgeTexts = Array.from(
      el.querySelectorAll(
        '.yt-badge-shape__text, .badge-shape-wiz__text, badge-shape, ytd-thumbnail-overlay-time-status-renderer'
      )
    ).map(n => (n.textContent || '').trim()).filter(Boolean);

    const isLive = badgeTexts.some(t => /^LIVE$/i.test(t) || /^UPCOMING$/i.test(t));
    const durText = badgeTexts.find(t => /^\d{1,3}:[0-5]\d(?::[0-5]\d)?$/.test(t))
      || badgeTexts.find(t => /\d{1,3}:[0-5]\d(?::[0-5]\d)?/.test(t))
      || '';

    out.push({
      video_id: vid,
      url: 'https://www.youtube.com/watch?v=' + vid,
      title,
      channel,
      duration_text: durText,
      is_live: isLive,
      source: sourceTag,
    });
  }
  return out;
}
"""


def collect_candidates_with_playwright(
    profile_id: str,
    profile_cfg: dict[str, Any],
    browser_channel: str,
    headless: bool,
    logger: logging.Logger,
) -> dict[str, dict[str, Any]]:
    """Open this profile's Chrome session and scrape Home, Subscriptions, and Search."""
    from playwright.sync_api import sync_playwright

    profile_dir = Path(profile_cfg["profile_dir"]).expanduser()
    profile_dir.mkdir(parents=True, exist_ok=True)
    min_secs = max(1, int(profile_cfg.get("min_duration_minutes", 23))) * 60
    candidates: dict[str, dict[str, Any]] = {}

    def _merge(items: list[dict[str, Any]], source_label: str) -> int:
        added = 0
        for item in items:
            vid = item.get("video_id")
            if not vid or item.get("is_live"):
                continue
            dur_sec = parse_duration_text(item.get("duration_text", ""))
            if dur_sec is not None and dur_sec < min_secs:
                continue
            if vid not in candidates:
                candidates[vid] = {
                    **item,
                    "duration_hint_sec": dur_sec,
                    "sources": [source_label],
                }
                added += 1
            else:
                if source_label not in candidates[vid]["sources"]:
                    candidates[vid]["sources"].append(source_label)
                if dur_sec and not candidates[vid].get("duration_hint_sec"):
                    candidates[vid]["duration_hint_sec"] = dur_sec
        return added

    def _scroll_and_collect(page: Any, source_label: str, scrolls: int = 3) -> int:
        page.wait_for_timeout(2000)
        _dismiss_youtube_consent_if_present(page)
        try:
            page.wait_for_selector(
                "ytd-rich-item-renderer, ytd-video-renderer, yt-lockup-view-model",
                timeout=7000,
            )
        except Exception:
            pass
        for _ in range(scrolls):
            page.evaluate("window.scrollBy(0, 1500)")
            page.wait_for_timeout(1200)
        items = page.evaluate(_EXTRACT_CARDS_JS, source_label)
        return _merge(items, source_label)

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel=browser_channel,
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
            viewport={"width": 1360, "height": 900},
        )
        page = context.pages[0] if context.pages else context.new_page()

        try:
            if profile_cfg.get("scrape_home", True):
                logger.info("[%s] Scraping YouTube Home feed...", profile_id)
                page.goto("https://www.youtube.com/", wait_until="domcontentloaded", timeout=30000)
                cnt = _scroll_and_collect(page, "home", scrolls=3)
                logger.info("[%s] Home feed matched %d candidate(s) >= %dm.", profile_id, cnt, min_secs // 60)

            if profile_cfg.get("scrape_subscriptions", True):
                logger.info("[%s] Scraping Subscriptions feed...", profile_id)
                page.goto(
                    "https://www.youtube.com/feed/subscriptions",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                cnt = _scroll_and_collect(page, "subscriptions", scrolls=2)
                logger.info("[%s] Subscriptions feed matched %d new candidate(s).", profile_id, cnt)

            if profile_cfg.get("scrape_search", True):
                keywords = [str(k).strip() for k in profile_cfg.get("keywords", []) if str(k).strip()]
                for kw in keywords[:6]:
                    logger.info("[%s] Searching YouTube (>20m): %s", profile_id, kw)
                    search_url = f"https://www.youtube.com/results?search_query={quote_plus(kw)}&sp=EgIYAg%3D%3D"
                    page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                    cnt = _scroll_and_collect(page, f"search:{kw}", scrolls=2)
                    logger.info("[%s] Search '%s' added %d new candidate(s).", profile_id, kw, cnt)
        finally:
            context.close()

    return candidates


def enrich_candidate(
    candidate: dict[str, Any],
    min_duration_minutes: int,
    fetch_transcripts: bool,
    yt_dlp_path: str,
) -> dict[str, Any] | None:
    """Fetch full metadata, heatmap peaks, virality & transcript via yt-dlp."""
    url = candidate["url"]
    res = subprocess.run(
        [yt_dlp_path, "--skip-download", "--no-warnings", "--no-playlist", *_get_yt_dlp_cookie_args(), "-J", url],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        info = json.loads(res.stdout)
    except Exception:
        return None

    if info.get("is_live"):
        return None

    duration_sec = int(info.get("duration") or 0)
    tier_info = classify_tier(duration_sec, min_duration_minutes)
    if tier_info is None:
        return None

    heatmap_peaks = extract_heatmap_peaks(info.get("heatmap"))

    transcript_text = ""
    transcript_lang = ""
    transcript_lines = 0
    if fetch_transcripts:
        lang_key, track = pick_best_caption_track(info)
        if track:
            transcript_text, transcript_lines = fetch_transcript_from_track(track)
            transcript_lang = lang_key or ""
        if not transcript_text:
            transcript_text, transcript_lang, transcript_lines = _fetch_transcript_via_ytdlp_subs(url, yt_dlp_path)

    view_count = int(info.get("view_count") or 0)
    sub_count = info.get("channel_follower_count")
    sub_count_int = int(sub_count) if isinstance(sub_count, (int, float)) and sub_count > 0 else None

    scores = compute_virality_and_reliability(
        duration_seconds=duration_sec,
        view_count=view_count,
        subscriber_count=sub_count_int,
        upload_date=info.get("upload_date"),
        heatmap_peaks=heatmap_peaks,
        has_transcript=bool(transcript_text),
    )

    chapters_raw = info.get("chapters") or []
    chapters = [
        {
            "start_sec": int(round(c.get("start_time", 0))),
            "timestamp": format_hms(c.get("start_time", 0)),
            "title": str(c.get("title", "")).strip(),
        }
        for c in chapters_raw[:25]
        if c.get("title")
    ]

    vid = str(info.get("id") or candidate["video_id"])
    thumb = str(info.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg")

    return {
        "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "title": str(info.get("title") or candidate.get("title") or "Untitled Video"),
        "channel": str(info.get("channel") or info.get("uploader") or candidate.get("channel") or "Unknown Channel"),
        "channel_url": str(info.get("channel_url") or info.get("uploader_url") or ""),
        "thumbnail": thumb,
        "duration_seconds": duration_sec,
        "duration_label": format_duration_human(duration_sec),
        **tier_info,
        "view_count": view_count,
        "subscriber_count": sub_count_int,
        "upload_date": info.get("upload_date"),
        **scores,
        "sources": list(candidate.get("sources") or []),
        "heatmap_peaks": heatmap_peaks,
        "chapters": chapters,
        "transcript_text": transcript_text,
        "transcript_lang": transcript_lang,
        "transcript_lines": transcript_lines,
        "has_transcript": bool(transcript_text),
        "status": "unattended",
        "scraped_at": datetime.now().isoformat(timespec="seconds"),
        "approved_at": None,
    }


def _select_balanced_candidates(fresh: list[dict[str, Any]], max_results: int) -> list[dict[str, Any]]:
    """Round-robin across sources (Home, Subs, each Search keyword), longest videos first."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for item in fresh:
        sources = item.get("sources") or ["search"]
        primary = "home" if "home" in sources else ("subscriptions" if "subscriptions" in sources else sources[0])
        buckets.setdefault(primary, []).append(item)

    # Sort each bucket by duration descending (preferring 10h+, 5h+, 2.5h+ first)
    for bucket in buckets.values():
        bucket.sort(key=lambda x: int(x.get("duration_hint_sec") or 0), reverse=True)

    # Put home & subscriptions first, then search buckets
    ordered_keys = [k for k in ("home", "subscriptions") if k in buckets]
    ordered_keys.extend(k for k in buckets if k not in ("home", "subscriptions"))

    selected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    while len(selected) < max_results:
        progressed = False
        for k in ordered_keys:
            chosen = next(
                (cand for cand in buckets[k] if cand["video_id"] not in seen_ids),
                None,
            )
            if chosen:
                seen_ids.add(chosen["video_id"])
                selected.append(chosen)
                progressed = True
                if len(selected) >= max_results:
                    break
        if not progressed:
            break
    return selected


def run_scrape(profile_id: str, logger: logging.Logger | None = None) -> dict[str, Any]:
    """Run a full scrape cycle for one Idea Extractor profile."""
    log = logger or setup_idea_logging()
    cfg = load_idea_config()
    profiles = cfg.get("profiles", {})
    if profile_id not in profiles:
        raise ValueError(f"Unknown scraper profile '{profile_id}'")

    pcfg = profiles[profile_id]
    min_mins = max(1, int(pcfg.get("min_duration_minutes", 23)))
    max_results = max(1, int(pcfg.get("max_results_per_run", 24)))
    fetch_transcripts = bool(pcfg.get("fetch_transcripts", True))
    yt_dlp_path = str(cfg.get("yt_dlp_path") or DEFAULT_YT_DLP)

    existing_data = load_profile_data(profile_id)
    existing_items = existing_data.get("items", {})
    dismissed = set(existing_data.get("dismissed_ids", []))

    log.info("[%s] Starting YouTube scrape (%s | min %dm | max %d)...", profile_id, pcfg.get("name", profile_id), min_mins, max_results)
    candidates = collect_candidates_with_playwright(
        profile_id=profile_id,
        profile_cfg=pcfg,
        browser_channel=cfg.get("browser_channel", "chrome"),
        headless=bool(cfg.get("headless", False)),
        logger=log,
    )

    fresh: list[dict[str, Any]] = []
    for vid, cand in candidates.items():
        if vid in dismissed:
            continue
        if vid in existing_items and existing_items[vid].get("status") == "approved":
            continue
        fresh.append(cand)

    to_process = _select_balanced_candidates(fresh, max_results)
    log.info("[%s] Collected %d total candidates; enriching %d fresh video(s)...", profile_id, len(candidates), len(to_process))

    enriched: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(enrich_candidate, cand, min_mins, fetch_transcripts, yt_dlp_path)
            for cand in to_process
        ]
        for fut in concurrent.futures.as_completed(futures):
            try:
                rec = fut.result()
                if rec:
                    enriched.append(rec)
                    log.info(
                        "[%s] + %s | %s (%s) | Score %d | Transcript: %d lines",
                        profile_id,
                        rec["tier_label"],
                        rec["duration_label"],
                        rec["title"][:45],
                        rec["virality_score"],
                        rec["transcript_lines"],
                    )
            except Exception as exc:
                log.warning("[%s] Enrichment error: %s", profile_id, exc)

    now_iso = datetime.now().isoformat(timespec="seconds")
    added_count = 0
    with _data_lock(profile_id):
        path = _data_path(profile_id)
        data = _default_profile_data()
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = _default_profile_data()
        data.setdefault("items", {})
        data.setdefault("dismissed_ids", [])

        for rec in enriched:
            vid = rec["video_id"]
            if vid in set(data["dismissed_ids"]):
                continue
            prev = data["items"].get(vid)
            if prev and prev.get("status") == "approved":
                continue
            data["items"][vid] = rec
            added_count += 1

        summary = f"Scraped {added_count} video(s) >= {min_mins}m at {datetime.now().strftime('%H:%M')}."
        data["last_scraped_at"] = now_iso
        data["last_scrape_summary"] = summary
        _write_profile_data_unlocked(profile_id, data)

    log.info("[%s] Finished scrape: %s", profile_id, summary)
    return {"profile_id": profile_id, "added": added_count, "summary": summary}


def set_item_status(profile_id: str, video_id: str, action: str) -> dict[str, Any]:
    """Approve (✓), unattend, or dismiss/delete (✕) a video cleanly."""
    with _data_lock(profile_id):
        path = _data_path(profile_id)
        data = _default_profile_data()
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        items = data.setdefault("items", {})
        dismissed = data.setdefault("dismissed_ids", [])

        if action == "approve":
            if video_id not in items:
                raise KeyError(f"Video '{video_id}' not found")
            items[video_id]["status"] = "approved"
            items[video_id]["approved_at"] = datetime.now().isoformat(timespec="seconds")
        elif action == "unattend":
            if video_id not in items:
                raise KeyError(f"Video '{video_id}' not found")
            items[video_id]["status"] = "unattended"
            items[video_id]["approved_at"] = None
        elif action == "dismiss":
            items.pop(video_id, None)
            if video_id not in dismissed:
                dismissed.append(video_id)
        else:
            raise ValueError(f"Unknown item action '{action}'")

        _write_profile_data_unlocked(profile_id, data)
        return {"ok": True, "action": action, "video_id": video_id}


def extract_and_approve_url(profile_id: str, url_or_id: str) -> dict[str, Any]:
    """Extract full metadata, heatmap & transcript for a YouTube URL and add directly to Approved Safe."""
    vid = extract_video_id(url_or_id)
    if not vid:
        raise ValueError("Invalid YouTube link or video ID.")

    cfg = load_idea_config()
    if profile_id not in cfg.get("profiles", {}):
        raise KeyError(f"Unknown idea profile '{profile_id}'")

    yt_dlp_path = str(cfg.get("yt_dlp_path") or DEFAULT_YT_DLP)
    candidate = {
        "video_id": vid,
        "url": f"https://www.youtube.com/watch?v={vid}",
        "sources": ["manual_extract"],
    }
    enriched = enrich_candidate(
        candidate,
        min_duration_minutes=0,
        fetch_transcripts=True,
        yt_dlp_path=yt_dlp_path,
    )
    if enriched is None:
        raise RuntimeError("Could not extract video metadata (video may be unavailable, private, or a live stream).")

    enriched["status"] = "approved"
    enriched["approved_at"] = datetime.now().isoformat(timespec="seconds")

    with _data_lock(profile_id):
        path = _data_path(profile_id)
        data = _default_profile_data()
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        items = data.setdefault("items", {})
        dismissed = data.setdefault("dismissed_ids", [])
        if vid in dismissed:
            dismissed.remove(vid)
        items[vid] = enriched
        _write_profile_data_unlocked(profile_id, data)

    return {"ok": True, "item": enriched}


def search_youtube_videos(query: str, max_results: int = 8) -> list[dict[str, Any]]:
    """Search YouTube via yt-dlp without opening a browser and return lightweight result cards."""
    clean_query = (query or "").strip()
    if not clean_query:
        return []
    cfg = load_idea_config()
    yt_dlp_path = str(cfg.get("yt_dlp_path") or DEFAULT_YT_DLP)
    limit = max(1, min(15, int(max_results)))
    res = subprocess.run(
        [
            yt_dlp_path,
            "--flat-playlist",
            "--dump-single-json",
            "--no-warnings",
            f"ytsearch{limit}:{clean_query}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        payload = json.loads(res.stdout)
    except Exception:
        return []

    results: list[dict[str, Any]] = []
    for entry in payload.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        vid = str(entry.get("id") or "").strip()
        if not vid or entry.get("live_status") == "is_live":
            continue
        dur_sec = int(entry.get("duration") or 0)
        results.append(
            {
                "video_id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": str(entry.get("title") or "Untitled Video"),
                "channel": str(entry.get("channel") or entry.get("uploader") or "Unknown Channel"),
                "duration_seconds": dur_sec,
                "duration_label": format_duration_human(dur_sec) if dur_sec > 0 else "Unknown",
                "view_count": int(entry.get("view_count") or 0),
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            }
        )
    return results


def clear_profile_items(profile_id: str, scope: str) -> dict[str, Any]:
    """
    Clear scraped video data safely without ever touching the Chrome profile directory.

    scope:
      - 'unattended': deletes only unsaved/unattended items (keeps approved safe)
      - 'approved': deletes only approved items
      - 'all': deletes both unattended and approved items
      - 'dismissed': clears hidden dismissed_ids history so crossed items can appear again
    """
    with _data_lock(profile_id):
        path = _data_path(profile_id)
        data = _default_profile_data()
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        items = data.setdefault("items", {})
        removed = 0

        if scope == "unattended":
            keep = {k: v for k, v in items.items() if v.get("status") == "approved"}
            removed = len(items) - len(keep)
            data["items"] = keep
        elif scope == "approved":
            keep = {k: v for k, v in items.items() if v.get("status") != "approved"}
            removed = len(items) - len(keep)
            data["items"] = keep
        elif scope == "all":
            removed = len(items)
            data["items"] = {}
        elif scope == "dismissed":
            removed = len(data.get("dismissed_ids", []))
            data["dismissed_ids"] = []
        else:
            raise ValueError(f"Unknown clear scope '{scope}'")

        _write_profile_data_unlocked(profile_id, data)
        return {"ok": True, "scope": scope, "removed": removed}


def get_item_transcript(profile_id: str, video_id: str) -> dict[str, Any]:
    """Return stored transcript text (or fetch on demand if not yet cached)."""
    data = load_profile_data(profile_id)
    item = data.get("items", {}).get(video_id)
    if not item:
        raise KeyError(f"Video '{video_id}' not found")
    if item.get("transcript_text"):
        return {
            "video_id": video_id,
            "title": item.get("title", ""),
            "transcript_text": item["transcript_text"],
            "transcript_lang": item.get("transcript_lang", ""),
            "transcript_lines": item.get("transcript_lines", 0),
        }

    # On-demand fetch fallback if scraped without transcript or caption retry needed
    cfg = load_idea_config()
    yt_dlp_path = str(cfg.get("yt_dlp_path") or DEFAULT_YT_DLP)
    res = subprocess.run(
        [yt_dlp_path, "--skip-download", "--no-warnings", "--no-playlist", *_get_yt_dlp_cookie_args(), "-J", item["url"]],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    text = ""
    lang = ""
    lines = 0
    if res.returncode == 0 and res.stdout.strip():
        try:
            info = json.loads(res.stdout)
            lang_key, track = pick_best_caption_track(info)
            if track:
                text, lines = fetch_transcript_from_track(track)
                lang = lang_key or ""
        except Exception:
            pass
    if not text:
        text, lang, lines = _fetch_transcript_via_ytdlp_subs(item["url"], yt_dlp_path)

    if text:
        with _data_lock(profile_id):
            path = _data_path(profile_id)
            if path.exists():
                with path.open("r", encoding="utf-8") as f:
                    cur = json.load(f)
                if video_id in cur.get("items", {}):
                    cur["items"][video_id]["transcript_text"] = text
                    cur["items"][video_id]["transcript_lang"] = lang
                    cur["items"][video_id]["transcript_lines"] = lines
                    cur["items"][video_id]["has_transcript"] = True
                    _write_profile_data_unlocked(profile_id, cur)

    return {
        "video_id": video_id,
        "title": item.get("title", ""),
        "transcript_text": text,
        "transcript_lang": lang,
        "transcript_lines": lines,
    }


def open_login_cli(profile_id: str) -> None:
    """Open Chrome window interactively for training/signing into a scraper profile."""
    from playwright.sync_api import sync_playwright

    cfg = load_idea_config()
    pcfg = cfg["profiles"][profile_id]
    profile_dir = Path(pcfg["profile_dir"]).expanduser()
    profile_dir.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel=cfg.get("browser_channel", "chrome"),
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
            viewport={"width": 1320, "height": 880},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.youtube.com", wait_until="domcontentloaded")
        print(f"Chrome opened for {profile_id}. Sign in, subscribe & like niche channels, then close Chrome.")
        while ctx.pages:
            try:
                ctx.pages[0].wait_for_timeout(500)
            except Exception:
                break
        ctx.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="YouTube Idea Scraper CLI")
    parser.add_argument("--login", action="store_true", help="Open Chrome profile for login/training")
    parser.add_argument("--scrape", action="store_true", help="Run YouTube scrape")
    parser.add_argument("--profile", type=str, help="Scraper profile ID (e.g. scraper_1)")
    parser.add_argument("--all", action="store_true", help="Run for all scraper profiles")
    args = parser.parse_args()

    logger = setup_idea_logging()
    cfg = load_idea_config()
    profiles = cfg.get("profiles", {})

    if args.login:
        if not args.profile or args.profile not in profiles:
            print("Provide --profile <id>", file=sys.stderr)
            return 1
        open_login_cli(args.profile)
        return 0

    if args.scrape:
        targets = list(profiles.keys()) if args.all else ([args.profile] if args.profile else [])
        if not targets or any(t not in profiles for t in targets):
            print("Provide valid --profile <id> or --all", file=sys.stderr)
            return 1
        for pid in targets:
            run_scrape(pid, logger)
        return 0

    for pid in profiles:
        data = load_profile_data(pid)
        items = data.get("items", {})
        unattended = sum(1 for v in items.values() if v.get("status") != "approved")
        approved = sum(1 for v in items.values() if v.get("status") == "approved")
        print(f"{pid} ({profiles[pid].get('name')}): {unattended} unattended, {approved} approved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
