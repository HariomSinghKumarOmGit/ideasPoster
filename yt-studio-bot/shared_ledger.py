#!/usr/bin/env python3
"""
Shared Multi-Platform Upload Ledger.

Coordinates video folders shared across multiple platforms/profiles (e.g., YouTube + Instagram).
Each profile tracks which files it has uploaded inside logs/shared_upload_ledger.json using
advisory file locks so concurrent uploads stay safe. A shared file is deleted locally only once
every active profile targeting that folder (with after_upload='shared_delete') has uploaded it.
"""

from __future__ import annotations

import fcntl
import json
import subprocess
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

BASE_DIR = Path(__file__).resolve().parent
YT_CONFIG_PATH = BASE_DIR / "channels.json"
META_CONFIG_PATH = BASE_DIR / "meta_accounts.json"
LOG_DIR = BASE_DIR / "logs"
LEDGER_PATH = LOG_DIR / "shared_upload_ledger.json"
LOCK_PATH = LOG_DIR / ".shared_upload_ledger.lock"


def normalize_folder(folder_path: str | Path) -> str:
    """Return canonical resolved folder path string."""
    return str(Path(folder_path).expanduser().resolve())


@contextmanager
def _ledger_lock() -> Iterator[None]:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_ledger_unlocked() -> dict[str, dict[str, Any]]:
    if not LEDGER_PATH.exists():
        return {}
    try:
        with LEDGER_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_ledger_unlocked(data: dict[str, dict[str, Any]]) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = LEDGER_PATH.with_suffix(".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    tmp_path.replace(LEDGER_PATH)


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_all_profiles() -> list[dict[str, str]]:
    """Return all configured profiles across YouTube and Meta/Instagram."""
    profiles: list[dict[str, str]] = []

    yt_cfg = _read_json_safe(YT_CONFIG_PATH)
    for cid, cfg in yt_cfg.get("channels", {}).items():
        folder = str(cfg.get("video_folder", "")).strip()
        profiles.append(
            {
                "key": f"youtube:{cid}",
                "platform": "youtube",
                "platform_label": "YouTube",
                "id": cid,
                "name": str(cfg.get("name", cid)),
                "video_folder": normalize_folder(folder) if folder else "",
                "after_upload": str(cfg.get("after_upload", "delete")).lower(),
            }
        )

    meta_cfg = _read_json_safe(META_CONFIG_PATH)
    for aid, cfg in meta_cfg.get("accounts", {}).items():
        folder = str(cfg.get("video_folder", "")).strip()
        profiles.append(
            {
                "key": f"instagram:{aid}",
                "platform": "instagram",
                "platform_label": "Instagram",
                "id": aid,
                "name": str(cfg.get("name", aid)),
                "video_folder": normalize_folder(folder) if folder else "",
                "after_upload": str(cfg.get("after_upload", "shared_delete")).lower(),
                "max_file_size_mb": float(cfg.get("max_file_size_mb", 1024.0)),
                "max_duration_seconds": float(cfg.get("max_duration_seconds", 90.0)),
            }
        )

    return profiles


def _is_instagram_reel_eligible(
    video_path: Path,
    max_size_mb: float = 1024.0,
    max_duration_sec: float = 90.0,
) -> bool:
    """
    Return False only when ffprobe confirms `video_path` is ineligible for Instagram Reels
    (e.g. 16:9 / non-9:16 aspect ratio, or over max_size_mb when not trimmable).
    Fails safe (returns True) if ffprobe is unavailable or fails.
    """
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,duration:stream_tags=rotate:format=duration",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode != 0:
            return True
        data = json.loads(res.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return True
        stream = streams[0]
        width = int(stream.get("width", 0))
        height = int(stream.get("height", 0))
        if width <= 0 or height <= 0:
            return True
        rotate = int((stream.get("tags") or {}).get("rotate", 0) or 0)
        if rotate % 180 != 0:
            width, height = height, width

        ratio = width / height
        if not (height > width and 0.50 <= ratio <= 0.65):
            return False

        duration_sec: float | None = None
        raw_dur = stream.get("duration") or (data.get("format") or {}).get("duration")
        if raw_dur is not None:
            try:
                parsed = float(raw_dur)
                if parsed > 0:
                    duration_sec = parsed
            except (TypeError, ValueError):
                pass

        if duration_sec is None or duration_sec <= max_duration_sec:
            size_mb = video_path.stat().st_size / (1024 * 1024)
            if size_mb > max_size_mb:
                return False
        return True
    except Exception:
        return True


def _required_keys_for_file(
    sharing: list[dict[str, Any]],
    video_path: Path,
    current_profile_key: str | None = None,
) -> list[str]:
    """Return profile keys that must upload `video_path` before shared_delete can remove it."""
    required_keys: list[str] = []
    file_exists = video_path.exists()
    reel_eligible_cache: dict[tuple[float, float], bool] = {}

    for p in sharing:
        if p["after_upload"] not in ("shared_delete", "delete"):
            continue
        key = p["key"]
        if (
            p["platform"] == "instagram"
            and key != current_profile_key
            and file_exists
        ):
            limits = (
                float(p.get("max_file_size_mb", 1024.0)),
                float(p.get("max_duration_seconds", 90.0)),
            )
            if limits not in reel_eligible_cache:
                reel_eligible_cache[limits] = _is_instagram_reel_eligible(
                    video_path, max_size_mb=limits[0], max_duration_sec=limits[1]
                )
            if not reel_eligible_cache[limits]:
                continue
        required_keys.append(key)

    if current_profile_key and current_profile_key not in required_keys:
        required_keys.append(current_profile_key)
    return required_keys


def get_profiles_for_folder(folder_path: str | Path) -> list[dict[str, str]]:
    """Return all profiles across all platforms pointing to the same video folder."""
    if not str(folder_path).strip():
        return []
    target = normalize_folder(folder_path)
    return [p for p in get_all_profiles() if p["video_folder"] == target]


def get_folder_ledger(folder_path: str | Path) -> dict[str, dict[str, Any]]:
    """Return a snapshot of the ledger entries for a given folder."""
    if not str(folder_path).strip():
        return {}
    folder_key = normalize_folder(folder_path)
    with _ledger_lock():
        ledger = _read_ledger_unlocked()
        return dict(ledger.get(folder_key, {}))


def is_uploaded_by(folder_path: str | Path, video_path: Path, profile_key: str) -> bool:
    """Return True if profile_key has already uploaded video_path in the shared ledger."""
    folder_key = normalize_folder(folder_path)
    with _ledger_lock():
        ledger = _read_ledger_unlocked()
        entry = ledger.get(folder_key, {}).get(video_path.name)
        if not entry:
            return False
        uploaded_by = entry.get("uploaded_by", [])
        if profile_key not in uploaded_by:
            return False
        try:
            recorded_size = entry.get("size")
            if recorded_size is not None and video_path.exists():
                return int(recorded_size) == video_path.stat().st_size
        except OSError:
            pass
        return True


def record_shared_upload(
    folder_path: str | Path,
    video_path: Path,
    profile_key: str,
) -> tuple[bool, list[str], list[str]]:
    """
    Record that `profile_key` uploaded `video_path`.

    Returns:
        (ready_to_delete, uploaded_by_keys, missing_profile_keys)
    """
    folder_key = normalize_folder(folder_path)
    sharing = get_profiles_for_folder(folder_key)
    required_keys = _required_keys_for_file(sharing, video_path, current_profile_key=profile_key)

    try:
        file_size = video_path.stat().st_size if video_path.exists() else None
    except OSError:
        file_size = None

    with _ledger_lock():
        ledger = _read_ledger_unlocked()
        folder_entries = ledger.setdefault(folder_key, {})

        # Prune stale filenames no longer on disk
        stale_names = [
            fname
            for fname in list(folder_entries.keys())
            if fname != video_path.name and not (Path(folder_key) / fname).exists()
        ]
        for fname in stale_names:
            folder_entries.pop(fname, None)

        entry = folder_entries.setdefault(video_path.name, {"uploaded_by": []})
        if file_size is not None:
            entry["size"] = file_size
        uploaded_by: list[str] = list(entry.get("uploaded_by", []))
        if profile_key not in uploaded_by:
            uploaded_by.append(profile_key)
        entry["uploaded_by"] = uploaded_by
        entry["updated_at"] = datetime.now().isoformat(timespec="seconds")

        missing = [k for k in required_keys if k not in uploaded_by]
        ready_to_delete = len(missing) == 0

        if ready_to_delete:
            folder_entries.pop(video_path.name, None)
            if not folder_entries:
                ledger.pop(folder_key, None)

        _write_ledger_unlocked(ledger)
        return ready_to_delete, uploaded_by, missing


def remove_ledger_entry(folder_path: str | Path, filename: str) -> None:
    """Remove a specific file entry from the shared ledger."""
    folder_key = normalize_folder(folder_path)
    with _ledger_lock():
        ledger = _read_ledger_unlocked()
        folder_entries = ledger.get(folder_key)
        if not folder_entries:
            return
        if filename in folder_entries:
            folder_entries.pop(filename, None)
            if not folder_entries:
                ledger.pop(folder_key, None)
            _write_ledger_unlocked(ledger)


def reconcile_shared_folder(folder_path: str | Path) -> dict[str, int]:
    """
    Prune stale ledger entries and delete any already-uploaded files that are
    ineligible for remaining peer platforms (e.g. 16:9 videos already uploaded to
    YouTube in a folder shared with Instagram).
    """
    folder_key = normalize_folder(folder_path)
    folder = Path(folder_key)
    sharing = get_profiles_for_folder(folder_key)
    deleted_files = 0
    pruned_entries = 0

    with _ledger_lock():
        ledger = _read_ledger_unlocked()
        folder_entries = ledger.get(folder_key)
        if not folder_entries:
            return {"deleted_files": 0, "pruned_entries": 0}

        for fname in list(folder_entries.keys()):
            video_path = folder / fname
            if not video_path.exists():
                folder_entries.pop(fname, None)
                pruned_entries += 1
                continue

            entry = folder_entries[fname]
            uploaded_by = set(entry.get("uploaded_by", []))
            required_keys = _required_keys_for_file(sharing, video_path)
            if required_keys and all(k in uploaded_by for k in required_keys):
                video_path.unlink(missing_ok=True)
                sidecar = video_path.with_suffix(".json")
                if sidecar.exists():
                    sidecar.unlink(missing_ok=True)
                folder_entries.pop(fname, None)
                deleted_files += 1

        if not folder_entries:
            ledger.pop(folder_key, None)
        if deleted_files or pruned_entries:
            _write_ledger_unlocked(ledger)

    return {"deleted_files": deleted_files, "pruned_entries": pruned_entries}


def record_viral_shared_upload(
    manifest_id: str,
    video_path: Path,
    profile_key: str,
    required_keys: list[str],
) -> tuple[bool, list[str], list[str]]:
    """
    Track viral multi-platform uploads keyed by manifest_id + video path so
    shared files are only deleted after every target in the viral batch finishes.
    """
    bucket_key = f"viral:{manifest_id}"
    item_key = str(video_path.expanduser().resolve())
    unique_required = list(dict.fromkeys(k for k in required_keys if k))

    with _ledger_lock():
        ledger = _read_ledger_unlocked()
        bucket = ledger.setdefault(bucket_key, {})
        entry = bucket.setdefault(item_key, {"uploaded_by": []})
        uploaded_by: list[str] = list(entry.get("uploaded_by", []))
        if profile_key not in uploaded_by:
            uploaded_by.append(profile_key)
        entry["uploaded_by"] = uploaded_by
        entry["updated_at"] = datetime.now().isoformat(timespec="seconds")

        missing = [k for k in unique_required if k not in uploaded_by]
        ready_to_delete = len(missing) == 0
        if ready_to_delete:
            bucket.pop(item_key, None)
            if not bucket:
                ledger.pop(bucket_key, None)

        _write_ledger_unlocked(ledger)
        return ready_to_delete, uploaded_by, missing
