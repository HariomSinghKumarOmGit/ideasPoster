#!/usr/bin/env python3
"""
Canva Image -> Instagram Reel MP4 Auto-Converter.

Scans an account's image watch folder for Canva-generated images (.png, .jpg,
.jpeg, .webp), converts each into a crisp 1080x1920 (9:16) H.264 + silent AAC
MP4 Reel (6-10 seconds, configurable) ready for Meta Business Suite / YouTube
Shorts, places it in the target video_folder, and deletes the source image
after successful conversion.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
DEFAULT_FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"


def get_pending_images(watch_folder: str | Path | None) -> list[Path]:
    """Return sorted list of image files waiting in the watch folder (oldest first)."""
    if not watch_folder:
        return []
    folder = Path(watch_folder).expanduser()
    if not folder.exists() or not folder.is_dir():
        return []
    exts = set(IMAGE_EXTENSIONS)
    imgs = [
        p
        for p in folder.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in exts
    ]
    imgs.sort(key=lambda p: p.stat().st_mtime)
    return imgs


def _unique_output_path(output_dir: Path, stem: str) -> Path:
    candidate = output_dir / f"{stem}.mp4"
    idx = 2
    while candidate.exists():
        candidate = output_dir / f"{stem}_{idx}.mp4"
        idx += 1
    return candidate


def convert_image_to_reel(
    image_path: Path,
    output_dir: Path,
    duration_seconds: float = 8.0,
    ffmpeg_path: str = DEFAULT_FFMPEG,
) -> Path:
    """Convert one portrait/square/landscape image into a 1080x1920 MP4 Reel."""
    output_dir.mkdir(parents=True, exist_ok=True)
    dur = max(3.0, min(30.0, float(duration_seconds)))
    out_path = _unique_output_path(output_dir, image_path.stem)
    tmp_path = out_path.with_suffix(".tmp.mp4")

    # Blurred background fill + crisp foreground overlay handles any aspect ratio
    vf = (
        "split=2[bg][fg];"
        "[bg]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,boxblur=24:6[bgblur];"
        "[fg]scale=1080:1920:force_original_aspect_ratio=decrease[fgfit];"
        "[bgblur][fgfit]overlay=(W-w)/2:(H-h)/2,setsar=1,format=yuv420p"
    )

    cmd = [
        ffmpeg_path,
        "-y",
        "-loop",
        "1",
        "-i",
        str(image_path),
        "-f",
        "lavfi",
        "-i",
        "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t",
        f"{dur:.2f}",
        "-vf",
        vf,
        "-r",
        "30",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        "-movflags",
        "+faststart",
        str(tmp_path),
    ]

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size < 5000:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed converting {image_path.name}: {res.stderr[-300:]}")

    tmp_path.replace(out_path)
    return out_path


def convert_images_in_folder(
    watch_folder: str | Path | None,
    output_video_folder: str | Path,
    duration_seconds: float = 8.0,
    delete_source: bool = True,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Convert all pending Canva images in watch_folder into Reel MP4s and optionally delete sources."""
    images = get_pending_images(watch_folder)
    out_dir = Path(output_video_folder).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    converted: list[str] = []
    failed: list[str] = []

    for img in images:
        try:
            out_mp4 = convert_image_to_reel(img, out_dir, duration_seconds=duration_seconds)
            converted.append(out_mp4.name)
            if logger:
                logger.info("Converted Canva image '%s' -> Reel '%s' (%.1fs)", img.name, out_mp4.name, float(duration_seconds))
            if delete_source:
                img.unlink(missing_ok=True)
                if logger:
                    logger.info("Deleted source image '%s' after conversion.", img.name)
        except Exception as exc:
            failed.append(f"{img.name}: {exc}")
            if logger:
                logger.error("Image conversion error for '%s': %s", img.name, exc)

    return {
        "converted_count": len(converted),
        "converted_files": converted,
        "failed_count": len(failed),
        "errors": failed,
    }
