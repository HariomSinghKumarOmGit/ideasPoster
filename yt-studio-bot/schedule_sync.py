#!/usr/bin/env python3
"""
Shared schedule synchronization helpers for YouTube Studio & Meta/Instagram uploaders.

Keeps `publish_start_date` and `schedule_slot_index` aligned with the last
scheduled upload in the per-account upload log and ensures the next scheduled
slot is always in the future.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

_SCHED_VISIBILITY_RE = re.compile(r"schedule\s*\((\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\)")


def latest_scheduled_datetime_from_log(log_path: Path) -> datetime | None:
    """Return the latest scheduled publish datetime from an *_uploaded.json log."""
    if not log_path.exists():
        return None
    try:
        with log_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    latest: datetime | None = None
    for entry in data.get("uploads", []):
        vis = str(entry.get("visibility", ""))
        m = _SCHED_VISIBILITY_RE.search(vis)
        if not m:
            continue
        try:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if latest is None or dt > latest:
            latest = dt
    return latest


def parse_publish_slots(cfg: dict[str, Any]) -> list[tuple[int, int]]:
    """Parse `publish_slots` into a list of (hour, minute) tuples."""
    parsed: list[tuple[int, int]] = []
    for raw in cfg.get("publish_slots", []):
        s = str(raw).strip()
        if not s:
            continue
        try:
            h_str, m_str = s.split(":", 1)
            h, m = int(h_str), int(m_str)
            if 0 <= h <= 23 and 0 <= m <= 59:
                parsed.append((h, m))
        except ValueError:
            continue
    return parsed


def compute_slot_datetime(cfg: dict[str, Any], slot_index: int) -> datetime | None:
    """Compute scheduled datetime for `slot_index` without mutating config."""
    if str(cfg.get("visibility", "")).lower() != "schedule":
        return None
    start_str = str(cfg.get("publish_start_date", "")).strip()
    slots = parse_publish_slots(cfg)
    if not start_str or not slots:
        return None
    try:
        start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
    except ValueError:
        return None
    idx = max(0, int(slot_index))
    day_offset = idx // len(slots)
    hour, minute = slots[idx % len(slots)]
    target_date = start_date + timedelta(days=day_offset)
    return datetime(target_date.year, target_date.month, target_date.day, hour, minute)


def find_next_slot_after(
    slots: list[tuple[int, int]],
    after_dt: datetime | None,
    min_dt: datetime,
) -> tuple[date, int, datetime]:
    """Find the earliest (date, slot_index_in_day, datetime) >= min_dt and > after_dt."""
    start_search = min_dt.date()
    if after_dt is not None and after_dt.date() > start_search:
        start_search = after_dt.date()

    for day_offset in range(3650):
        d = start_search + timedelta(days=day_offset)
        for idx, (hour, minute) in enumerate(slots):
            cand = datetime(d.year, d.month, d.day, hour, minute)
            if cand < min_dt:
                continue
            if after_dt is not None and cand <= after_dt:
                continue
            return d, idx, cand
    raise ValueError("Could not find a valid future publish slot.")


def normalize_slot_cursor(cfg: dict[str, Any], slot_index: int) -> bool:
    """If slot_index has rolled past the end of a day's slots, advance publish_start_date."""
    if str(cfg.get("visibility", "")).lower() != "schedule":
        return False
    slots = parse_publish_slots(cfg)
    start_str = str(cfg.get("publish_start_date", "")).strip()
    if not slots or not start_str or slot_index < len(slots):
        return False
    try:
        start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
    except ValueError:
        return False
    day_offset = slot_index // len(slots)
    rem_idx = slot_index % len(slots)
    cfg["publish_start_date"] = (start_date + timedelta(days=day_offset)).strftime("%Y-%m-%d")
    cfg["schedule_slot_index"] = rem_idx
    return True


def auto_adjust_schedule_from_last_upload(
    cfg: dict[str, Any],
    log_path: Path,
    min_lead_minutes: int = 15,
    last_scheduled_dt: datetime | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """
    Auto-fix stale/drifted/colliding `publish_start_date` and `schedule_slot_index`
    from the last uploaded scheduled datetime and current time.

    Returns a summary dict if `cfg` was modified, or None if already valid.
    """
    if str(cfg.get("visibility", "")).lower() != "schedule":
        return None
    slots = parse_publish_slots(cfg)
    if not slots:
        return None

    now_dt = now or datetime.now()
    min_dt = now_dt + timedelta(minutes=min_lead_minutes)

    log_last_dt = latest_scheduled_datetime_from_log(log_path)
    candidates = [dt for dt in (log_last_dt, last_scheduled_dt) if dt is not None]
    effective_last_dt = max(candidates) if candidates else None

    start_str = str(cfg.get("publish_start_date", "")).strip()
    try:
        start_date = datetime.strptime(start_str, "%Y-%m-%d").date() if start_str else None
    except ValueError:
        start_date = None

    try:
        slot_idx = int(cfg.get("schedule_slot_index", 0) or 0)
    except (TypeError, ValueError):
        slot_idx = 0

    current_next_dt = compute_slot_datetime(cfg, slot_idx) if start_date is not None else None

    needs_fix = (
        start_date is None
        or current_next_dt is None
        or start_date < now_dt.date()
        or slot_idx < 0
        or slot_idx >= len(slots)
        or current_next_dt < min_dt
        or (effective_last_dt is not None and current_next_dt <= effective_last_dt)
    )
    if not needs_fix:
        return None

    new_date, new_idx, new_dt = find_next_slot_after(slots, effective_last_dt, min_dt)
    new_start_str = new_date.strftime("%Y-%m-%d")

    if cfg.get("publish_start_date") == new_start_str and int(cfg.get("schedule_slot_index", 0) or 0) == new_idx:
        return None

    cfg["publish_start_date"] = new_start_str
    cfg["schedule_slot_index"] = new_idx
    return {
        "publish_start_date": new_start_str,
        "schedule_slot_index": new_idx,
        "next_publish_dt": new_dt,
        "last_uploaded_dt": effective_last_dt,
    }
