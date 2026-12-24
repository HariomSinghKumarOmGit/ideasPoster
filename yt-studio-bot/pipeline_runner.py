#!/usr/bin/env python3
"""
End-to-End Per-Channel Pipeline Runner (Detached / Terminal-Safe).

Only runs when explicitly triggered by the user from the UI or CLI:
  1. Optionally generates Gemini timestamps in Chrome for approved videos missing timestamps
  2. Syncs the channel queue to MyCliper
  3. Runs MyCliper headlessly (`headless_queue.py`) to download & render clips into the channel folder
  4. Triggers ONLY that particular channel's mapped YouTube / Instagram uploaders (and optionally installs daily schedule)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

if hasattr(signal, "SIGHUP"):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

from gemini_timestamps import (
    generate_timestamps_for_channel,
    load_channel_queues,
    push_channel_queue_to_mycliper,
)
from idea_scraper import load_idea_config, load_profile_data
from meta_uploader import load_meta_config
from shared_ledger import normalize_folder
from studio_uploader import load_config as load_yt_config

BASE_DIR = Path(__file__).resolve().parent
ONELINECLIPS_ROOT = BASE_DIR.parent.parent
MYCLIPER_DIR = ONELINECLIPS_ROOT / "mycliper"
MYCLIPER_PYTHON = MYCLIPER_DIR / ".venv" / "bin" / "python3"
LOG_DIR = BASE_DIR / "logs"


def setup_pipeline_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("pipeline_runner")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        fh = logging.FileHandler(LOG_DIR / "pipeline_runner.log", encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(fh)
        logger.addHandler(sh)
    return logger


def resolve_channel_upload_targets(profile_id: str, pcfg: dict[str, Any]) -> dict[str, list[str]]:
    """
    Resolve which YouTube Studio & Meta/Instagram uploader profiles belong to this channel.
    Uses explicit `target_youtube_channels` / `target_meta_accounts` if set, otherwise matches
    by normalized output_folder == video_folder.
    """
    yt_cfg = load_yt_config()
    meta_cfg = load_meta_config()
    yt_map = yt_cfg.get("channels", {})
    meta_map = meta_cfg.get("accounts", {})

    explicit_yt = pcfg.get("target_youtube_channels")
    explicit_meta = pcfg.get("target_meta_accounts")

    out_folder = str(pcfg.get("output_folder") or "").strip()
    norm_out = normalize_folder(out_folder) if out_folder else ""

    if isinstance(explicit_yt, list):
        yt_targets = [cid for cid in explicit_yt if cid in yt_map]
    else:
        yt_targets = [
            cid
            for cid, c in yt_map.items()
            if norm_out and str(c.get("video_folder") or "").strip() and normalize_folder(c["video_folder"]) == norm_out
        ]

    if isinstance(explicit_meta, list):
        meta_targets = [aid for aid in explicit_meta if aid in meta_map]
    else:
        meta_targets = [
            aid
            for aid, a in meta_map.items()
            if norm_out and str(a.get("video_folder") or "").strip() and normalize_folder(a["video_folder"]) == norm_out
        ]

    return {"youtube": yt_targets, "instagram": meta_targets}


def _stream_subprocess(cmd: list[str], cwd: Path, logger: logging.Logger, prefix: str) -> int:
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        clean = line.rstrip()
        if clean:
            logger.info("[%s] %s", prefix, clean)
    return proc.wait()


def ensure_github_cloud_route(logger: logging.Logger | None = None) -> bool:
    """
    Ensures the GitHub Actions fast-internet download + auto-unzip route
    configured in `mycliper/.github_cloud_config.json` is active and that
    local `cookies.txt` is synced to GitHub secret `YT_COOKIES_TXT` before
    any pipeline or auto-bot run launches MyCliper.
    """
    log = logger or setup_pipeline_logging()
    cfg_path = MYCLIPER_DIR / ".github_cloud_config.json"
    if not cfg_path.exists():
        return False
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        token = os.environ.get("GITHUB_TOKEN", "").strip() or str(cfg.get("github_token", "")).strip()
        if not (cfg.get("use_cloud_backend", False) and token):
            return False
        repo = str(cfg.get("repo", "HariomSinghKumarOmGit/BulkClipper"))
        log.info("[CloudRoute] Active -> %s (GitHub Actions download + auto-unzip)", repo)
        py_bin = str(MYCLIPER_PYTHON) if MYCLIPER_PYTHON.exists() else sys.executable
        res = subprocess.run(
            [
                py_bin,
                "-c",
                "import sys; from cloud_runner import sync_cookies_to_github; sys.exit(0 if sync_cookies_to_github(force=False) else 1)",
            ],
            cwd=str(MYCLIPER_DIR),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        out = (res.stdout or "").strip()
        if out:
            log.info("[CloudRoute] %s", out.splitlines()[-1])
        if res.returncode != 0:
            err = (res.stderr or "").strip()
            log.warning("[CloudRoute] Cookie sync returned %d: %s", res.returncode, err or out)
        return True
    except Exception as exc:
        log.warning("[CloudRoute] Warning checking cloud route: %s", exc)
        return False


def launch_mycliper_ui(
    profile_id: str = "",
    ask_adjust: bool = True,
    auto_run: bool = False,
    from_pipeline: bool = True,
    skip_upload: bool = False,
    install_schedule: bool = False,
    output_dir: str = "",
    instance_name: str = "",
) -> subprocess.Popen[Any]:
    """Launch the offline MyCliper desktop UI preloaded with a channel's queue and/or specific output path."""
    py_bin = str(MYCLIPER_PYTHON) if MYCLIPER_PYTHON.exists() else sys.executable
    cmd = [py_bin, str(MYCLIPER_DIR / "studio_app.py")]
    if profile_id:
        cmd.extend(["--channel", profile_id])
    if output_dir:
        cmd.extend(["--output-dir", str(Path(output_dir).expanduser())])
    if instance_name:
        cmd.extend(["--name", instance_name])
    if auto_run:
        cmd.append("--auto-run")
    elif ask_adjust:
        cmd.append("--ask-adjust")
    if from_pipeline:
        cmd.append("--from-pipeline")
    if skip_upload:
        cmd.append("--skip-upload")
    if install_schedule:
        cmd.append("--install-schedule")
    ensure_github_cloud_route()
    return subprocess.Popen(
        cmd,
        cwd=str(MYCLIPER_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def run_channel_uploaders(
    profile_id: str,
    pcfg: dict[str, Any],
    install_schedule_after: bool = False,
    logger: logging.Logger | None = None,
) -> list[str]:
    """Trigger ONLY this particular channel's mapped YouTube & Meta uploaders."""
    log = logger or setup_pipeline_logging()
    targets = resolve_channel_upload_targets(profile_id, pcfg)
    yt_targets = targets["youtube"]
    meta_targets = targets["instagram"]
    log.info("[%s] Routing uploaders -> YouTube=%s, Instagram=%s", profile_id, yt_targets, meta_targets)

    ran_targets: list[str] = []
    for cid in yt_targets:
        if install_schedule_after:
            _stream_subprocess(
                [sys.executable, str(BASE_DIR / "studio_uploader.py"), "--install-schedule", "--channel", cid],
                cwd=BASE_DIR,
                logger=log,
                prefix=f"yt-sched:{cid}",
            )
        rc = _stream_subprocess(
            [sys.executable, str(BASE_DIR / "studio_uploader.py"), "--run-now", "--channel", cid],
            cwd=BASE_DIR,
            logger=log,
            prefix=f"yt-upload:{cid}",
        )
        if rc != 0:
            log.error("[%s] YouTube uploader '%s' exited with code %d.", profile_id, cid, rc)
        else:
            ran_targets.append(f"youtube:{cid}")

    for aid in meta_targets:
        if install_schedule_after:
            _stream_subprocess(
                [sys.executable, str(BASE_DIR / "meta_uploader.py"), "--install-schedule", "--account", aid],
                cwd=BASE_DIR,
                logger=log,
                prefix=f"ig-sched:{aid}",
            )
        rc = _stream_subprocess(
            [sys.executable, str(BASE_DIR / "meta_uploader.py"), "--run-now", "--account", aid],
            cwd=BASE_DIR,
            logger=log,
            prefix=f"ig-upload:{aid}",
        )
        if rc != 0:
            log.error("[%s] Meta uploader '%s' exited with code %d.", profile_id, aid, rc)
        else:
            ran_targets.append(f"instagram:{aid}")

    if not yt_targets and not meta_targets:
        out_folder = str(pcfg.get("output_folder") or "").strip()
        log.warning("[%s] No YouTube/Meta uploader channel matched output folder '%s'.", profile_id, out_folder)
    return ran_targets


def run_channel_pipeline(
    profile_id: str,
    video_ids: list[str] | None = None,
    gemini_profile_id: str | None = None,
    generate_missing_gemini: bool = True,
    install_schedule_after: bool = False,
    skip_upload: bool = False,
    headless: bool = False,
    auto_pilot: bool = False,
    upload_only: bool = False,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    log = logger or setup_pipeline_logging()
    idea_cfg = load_idea_config()
    pcfg = idea_cfg.get("profiles", {}).get(profile_id)
    if not pcfg:
        raise ValueError(f"Unknown channel profile '{profile_id}'")

    ch_name = pcfg.get("name", profile_id)
    if upload_only:
        log.info("[%s] === Running Channel Uploaders (%s) ===", profile_id, ch_name)
        ran_targets = run_channel_uploaders(profile_id, pcfg, install_schedule_after=install_schedule_after, logger=log)
        log.info("[%s] === Uploaders Completed (%s) ===", profile_id, ran_targets or "done")
        return {"ok": True, "uploaded_targets": ran_targets}

    log.info("[%s] === Starting Full Channel Pipeline (%s) ===", profile_id, ch_name)

    # 1. Generate Gemini timestamps if any approved videos are missing timestamps (or requested video_ids)
    if generate_missing_gemini:
        pdata = load_profile_data(profile_id)
        approved = [it for it in pdata.get("items", {}).values() if it.get("status") == "approved"]
        if video_ids:
            wanted = set(video_ids)
            needs_gem = [it for it in approved if it.get("video_id") in wanted and not it.get("generated_timestamps")]
        else:
            needs_gem = [it for it in approved if not it.get("generated_timestamps")]

        if needs_gem:
            log.info("[%s] Step 1/3: Generating Gemini timestamps for %d approved video(s)...", profile_id, len(needs_gem))
            gem_res = generate_timestamps_for_channel(
                profile_id=profile_id,
                video_ids=[it["video_id"] for it in needs_gem],
                gemini_profile_id=gemini_profile_id or None,
                sync_to_mycliper=True,
                logger=log,
            )
            log.info("[%s] Gemini step result: %s", profile_id, gem_res)
        else:
            log.info("[%s] Step 1/3: All queued/approved videos already have timestamps.", profile_id)

    # Check if there is anything ready to clip in this channel's routed queue
    qdoc = load_channel_queues()
    ch_q = qdoc.get("queues", {}).get(profile_id, {})
    pending_clip_items = [
        it
        for it in ch_q.get("items", [])
        if str(it.get("url", "")).strip()
        and str(it.get("timestamps", "")).strip()
        and str(it.get("status", "ready")).lower() != "clipped"
    ]
    if not pending_clip_items:
        log.warning("[%s] No unclipped items in channel queue. Nothing to clip.", profile_id)
        return {"ok": False, "message": "Channel queue has no pending items to clip."}

    # 2. Sync to MyCliper & either launch MyCliper UI (default) or run headless clipper
    sync_info = push_channel_queue_to_mycliper(profile_id)
    if not headless:
        log.info("[%s] Step 2/3: Opening MyCliper UI -> %s (%d video(s))...", profile_id, sync_info["output_folder"], len(pending_clip_items))
        launch_mycliper_ui(
            profile_id=profile_id,
            ask_adjust=not auto_pilot,
            auto_run=auto_pilot,
            from_pipeline=True,
            skip_upload=skip_upload,
            install_schedule=install_schedule_after,
        )
        if auto_pilot:
            log.info("[%s] MyCliper UI launched in Auto Pilot mode (no adjust prompt; auto-running queue).", profile_id)
        else:
            log.info("[%s] MyCliper UI launched! Waiting for user adjustment/run inside MyCliper.", profile_id)
        return {"ok": True, "launched_ui": True, "auto_pilot": auto_pilot, "queued": len(pending_clip_items), "uploaded_targets": []}

    ensure_github_cloud_route(log)
    log.info("[%s] Step 2/3: Running Headless MyCliper -> %s (%d video(s))...", profile_id, sync_info["output_folder"], len(pending_clip_items))

    py_bin = str(MYCLIPER_PYTHON) if MYCLIPER_PYTHON.exists() else sys.executable
    clip_rc = _stream_subprocess(
        [py_bin, str(MYCLIPER_DIR / "headless_queue.py"), "--channel", profile_id],
        cwd=MYCLIPER_DIR,
        logger=log,
        prefix=f"clipper:{profile_id}",
    )
    if clip_rc != 0:
        raise RuntimeError(f"Headless MyCliper exited with code {clip_rc}. Check pipeline log.")

    if skip_upload:
        log.info("[%s] Step 3/3: Skipped upload (--skip-upload).", profile_id)
        return {"ok": True, "clipped": len(pending_clip_items), "uploaded_targets": []}

    # 3. Trigger ONLY this particular channel's mapped uploader(s) & optional daily scheduler
    ran_targets = run_channel_uploaders(profile_id, pcfg, install_schedule_after=install_schedule_after, logger=log)

    log.info("[%s] === Pipeline Completed (%s) ===", profile_id, ran_targets or "clips ready")
    return {"ok": True, "clipped": len(pending_clip_items), "uploaded_targets": ran_targets}


def main() -> None:
    parser = argparse.ArgumentParser(description="Run full Idea -> Gemini -> Clipper -> Uploader pipeline for a channel.")
    parser.add_argument("--profile", required=True, help="Channel/Idea profile ID (e.g. scraper_1)")
    parser.add_argument("--videos", type=str, default="", help="Optional comma-separated approved video IDs")
    parser.add_argument("--gemini-profile", type=str, default="", help="Preferred Gemini Chrome profile")
    parser.add_argument("--no-gemini", action="store_true", help="Skip Gemini step and only clip+upload existing queue")
    parser.add_argument("--install-schedule", action="store_true", help="Also enable macOS daily schedule on target uploader(s)")
    parser.add_argument("--skip-upload", action="store_true", help="Only run Gemini + Clipper")
    parser.add_argument("--headless", action="store_true", help="Run headless_queue.py instead of opening MyCliper UI")
    parser.add_argument("--auto-pilot", action="store_true", help="Launch MyCliper UI and auto-run queue without asking for adjustments")
    parser.add_argument("--upload-only", action="store_true", help="Only run mapped YouTube/Instagram uploaders")
    args = parser.parse_args()

    log = setup_pipeline_logging()
    if sys.platform == "darwin" and Path("/usr/bin/caffeinate").exists():
        try:
            subprocess.Popen(
                ["/usr/bin/caffeinate", "-dims", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
    vids = [v.strip() for v in args.videos.split(",") if v.strip()] if args.videos else None
    try:
        res = run_channel_pipeline(
            profile_id=args.profile,
            video_ids=vids,
            gemini_profile_id=args.gemini_profile or None,
            generate_missing_gemini=not args.no_gemini,
            install_schedule_after=args.install_schedule,
            skip_upload=args.skip_upload,
            headless=args.headless,
            auto_pilot=args.auto_pilot,
            upload_only=args.upload_only,
            logger=log,
        )
        if not res.get("ok"):
            sys.exit(1)
    except Exception as exc:
        log.error("[%s] Pipeline failed: %s", args.profile, exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
