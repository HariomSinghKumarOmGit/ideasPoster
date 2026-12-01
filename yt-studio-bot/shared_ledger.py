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
            }
        )

    return profiles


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
    required_keys = [
        p["key"]
        for p in sharing
        if p["after_upload"] in ("shared_delete", "delete")
    ]
    if profile_key not in required_keys:
        required_keys.append(profile_key)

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
