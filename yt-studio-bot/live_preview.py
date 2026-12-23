"""Live Preview Box & macOS Notification helper for yt-studio-bot.

Lets YouTube Studio, Meta Business Suite, and Gemini Chrome profiles run in
non-intrusive background (headless) mode while streaming lightweight JPEG
snapshots into logs/live_previews/ so the AutoHub Web UI can show every active
profile side-by-side inside a preview box without stealing window focus.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

BOT_DIR = Path(__file__).resolve().parent
PREVIEW_DIR = BOT_DIR / "logs" / "live_previews"
_SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def make_preview_key(bot: str, profile_id: str) -> str:
    b = _SAFE_KEY_RE.sub("_", str(bot or "bot").strip().lower()).strip("_") or "bot"
    p = _SAFE_KEY_RE.sub("_", str(profile_id or "default").strip()).strip("_") or "default"
    return f"{b}_{p}"


def resolve_headless(
    global_cfg: dict[str, Any] | None,
    profile_cfg: dict[str, Any] | None = None,
    default: bool = True,
) -> bool:
    """Resolve per-profile headless ('box mode') flag, falling back to global config."""
    if isinstance(profile_cfg, dict) and isinstance(profile_cfg.get("headless"), bool):
        return bool(profile_cfg["headless"])
    if isinstance(global_cfg, dict) and isinstance(global_cfg.get("headless"), bool):
        return bool(global_cfg["headless"])
    return bool(default)


_CACHED_CHROME_UA: str | None = None


def get_clean_chrome_user_agent() -> str:
    """Return a clean desktop Chrome User-Agent without 'HeadlessChrome'."""
    global _CACHED_CHROME_UA
    if _CACHED_CHROME_UA:
        return _CACHED_CHROME_UA
    major = "131"
    for chrome_bin in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "google-chrome",
        "chromium",
    ):
        try:
            out = subprocess.check_output(
                [chrome_bin, "--version"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).strip()
            m = re.search(r"(\d+)\.", out)
            if m:
                major = m.group(1)
                break
        except Exception:
            continue
    _CACHED_CHROME_UA = (
        f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )
    return _CACHED_CHROME_UA


def build_context_kwargs(headless: bool) -> dict[str, Any]:
    """Return extra launch_persistent_context kwargs so headless Chrome looks normal to YouTube/Meta/Gemini."""
    if not headless:
        return {}
    return {"user_agent": get_clean_chrome_user_agent()}


def build_chrome_args(headless: bool, extra: list[str] | None = None) -> list[str]:
    """Return Chrome launch flags that avoid stealing focus or playing audio in box mode."""
    args = ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"]
    if extra:
        for item in extra:
            if item not in args:
                args.append(item)
    if headless:
        for flag in ("--headless=new", "--mute-audio", "--no-first-run", "--no-default-browser-check"):
            if flag not in args:
                args.append(flag)
    return args


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + f".{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    _atomic_write_bytes(target, json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"))


def _escape_applescript(text: str) -> str:
    return str(text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").strip()


def notify_macos(
    title: str,
    message: str,
    subtitle: str = "",
    sound: str = "Glass",
) -> None:
    """Send a non-blocking macOS notification. Never raises on failure."""
    if not title and not message:
        return
    try:
        t = _escape_applescript(title[:120])
        m = _escape_applescript(message[:220])
        s = _escape_applescript(subtitle[:120])
        script = f'display notification "{m}" with title "{t}"'
        if s:
            script += f' subtitle "{s}"'
        if sound:
            script += f' sound name "{_escape_applescript(sound)}"'
        subprocess.Popen(
            ["osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def get_preview_image_path(key: str) -> Path | None:
    safe = _SAFE_KEY_RE.sub("_", str(key or "").strip())
    if not safe:
        return None
    path = (PREVIEW_DIR / f"{safe}.jpg").resolve()
    try:
        path.relative_to(PREVIEW_DIR.resolve())
    except ValueError:
        return None
    return path if path.exists() else None


def clear_preview(bot: str, profile_id: str) -> None:
    key = make_preview_key(bot, profile_id)
    for ext in (".jpg", ".json"):
        p = PREVIEW_DIR / f"{key}{ext}"
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass


def _is_likely_blank_jpeg(raw: bytes) -> bool:
    """Detect nearly-empty solid white/black 1280x860 JPEGs so we never overwrite a good frame."""
    return len(raw) < 12000


def _enrich_with_config_headless(item: dict[str, Any]) -> None:
    """Ensure each preview card reflects the latest saved per-profile headless setting."""
    bot = str(item.get("bot") or "").lower()
    pid = str(item.get("profile_id") or "")
    cfg_file = {"yt": "channels.json", "meta": "meta_accounts.json", "gemini": "gemini_config.json"}.get(bot)
    section = {"yt": "channels", "meta": "accounts", "gemini": "profiles"}.get(bot)
    if not cfg_file or not section or not pid:
        return
    try:
        full_cfg = json.loads((BOT_DIR / cfg_file).read_text(encoding="utf-8"))
        pcfg = (full_cfg.get(section) or {}).get(pid) or {}
        if "running_headless" not in item:
            item["running_headless"] = bool(item.get("headless", True))
        item["headless"] = resolve_headless(full_cfg, pcfg, default=True)
    except Exception:
        pass


def list_live_previews() -> list[dict[str, Any]]:
    """Return metadata for all live preview boxes, sorted with running ones first."""
    if not PREVIEW_DIR.exists():
        return []
    now = time.time()
    items: list[dict[str, Any]] = []
    for meta_file in sorted(PREVIEW_DIR.glob("*.json")):
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        key = str(data.get("key") or meta_file.stem)
        img_file = PREVIEW_DIR / f"{key}.jpg"
        data["has_image"] = img_file.exists()
        if img_file.exists():
            try:
                data["image_mtime"] = round(img_file.stat().st_mtime, 2)
            except Exception:
                data["image_mtime"] = 0
        else:
            data["image_mtime"] = 0

        # Detect stale running entries (process exited without updating finish state)
        status = str(data.get("status") or "idle")
        updated_ts = float(data.get("updated_ts") or 0.0)
        pid = data.get("pid")
        pid_alive = False
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
                pid_alive = True
            except OSError:
                pid_alive = False
        if status == "running" and not pid_alive and (now - updated_ts) > 5:
            data["status"] = "stopped"
            data["message"] = data.get("message") or "Stopped"
        data["is_active"] = data.get("status") in ("running", "needs_login")
        _enrich_with_config_headless(data)
        items.append(data)

    rank = {"needs_login": 0, "running": 1, "error": 2, "done": 3, "stopped": 4, "idle": 5}
    items.sort(key=lambda x: (rank.get(str(x.get("status")), 9), -float(x.get("updated_ts") or 0)))
    return items


def set_preview_headless_meta(bot: str, profile_id: str, headless: bool) -> None:
    """Update the headless flag inside an existing preview JSON immediately so the UI never snaps back."""
    key = make_preview_key(bot, profile_id)
    meta_file = PREVIEW_DIR / f"{key}.json"
    if not meta_file.exists():
        return
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data["headless"] = bool(headless)
            _atomic_write_json(meta_file, data)
    except Exception:
        pass


class PreviewSession:
    """Thread-safe (same-thread Playwright) live preview snapshot recorder."""

    def __init__(
        self,
        bot: str,
        profile_id: str,
        label: str,
        headless: bool = True,
        min_interval_sec: float = 1.2,
    ) -> None:
        self.bot = str(bot).strip().lower()
        self.profile_id = str(profile_id).strip()
        self.label = str(label or profile_id).strip()
        self.headless = bool(headless)
        self.key = make_preview_key(self.bot, self.profile_id)
        self.min_interval_sec = max(0.5, float(min_interval_sec))
        self.meta_path = PREVIEW_DIR / f"{self.key}.json"
        self.img_path = PREVIEW_DIR / f"{self.key}.jpg"
        self._last_capture_ts = 0.0
        self._frame_seq = 0
        self._last_status = "running"
        self._last_message = "Starting browser..."
        self._last_url = ""
        self._started_at = datetime.now().isoformat(timespec="seconds")
        self._attached_pages: set[int] = set()
        self.update(status="running", message="Starting browser...", force=True)

    def _write_meta(self) -> None:
        payload = {
            "key": self.key,
            "bot": self.bot,
            "profile_id": self.profile_id,
            "label": self.label,
            "headless": self.headless,
            "status": self._last_status,
            "message": self._last_message,
            "url": self._last_url,
            "pid": os.getpid(),
            "frame_seq": self._frame_seq,
            "started_at": self._started_at,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "updated_ts": round(time.time(), 2),
        }
        try:
            _atomic_write_json(self.meta_path, payload)
        except Exception:
            pass

    def update(
        self,
        status: str | None = None,
        message: str | None = None,
        url: str | None = None,
        force: bool = False,
    ) -> None:
        changed = force
        if status is not None and status != self._last_status:
            self._last_status = status
            changed = True
        if message is not None and message != self._last_message:
            self._last_message = str(message)[:240]
            changed = True
        if url is not None and url != self._last_url:
            self._last_url = str(url)[:300]
            changed = True
        if changed:
            self._write_meta()

    def capture(
        self,
        page: Any,
        status: str | None = None,
        message: str | None = None,
        force: bool = False,
    ) -> bool:
        if page is None:
            return False
        now = time.time()
        if not force and (now - self._last_capture_ts) < self.min_interval_sec:
            if status is not None or message is not None:
                self.update(status=status, message=message)
            return False
        self._last_capture_ts = now
        try:
            if page.is_closed():
                return False
            url = ""
            try:
                url = str(page.url or "")
            except Exception:
                pass
            if not url or url.startswith("about:blank"):
                if status is not None or message is not None:
                    self.update(status=status, message=message, url=url)
                return False
            raw = page.screenshot(
                type="jpeg",
                quality=82,
                timeout=3000,
                full_page=False,
            )
            if _is_likely_blank_jpeg(raw) and self.img_path.exists():
                if status is not None or message is not None:
                    self.update(status=status, message=message, url=url)
                return False
            _atomic_write_bytes(self.img_path, raw)
            self._frame_seq += 1
            self.update(status=status, message=message, url=url, force=True)
            return True
        except Exception:
            if status is not None or message is not None:
                self.update(status=status, message=message)
            return False

    def attach_page(self, page: Any) -> None:
        """Gently wrap page.wait_for_timeout and page.goto to refresh preview frames automatically."""
        if page is None or id(page) in self._attached_pages:
            return
        self._attached_pages.add(id(page))
        session = self

        orig_wait = page.wait_for_timeout

        def _wrapped_wait(timeout: float) -> Any:
            try:
                ms = float(timeout or 0)
            except Exception:
                return orig_wait(timeout)
            # Chunk long waits so live preview stays smooth without hurting speed.
            if ms <= 1600:
                res = orig_wait(ms)
                session.capture(page)
                return res
            remaining = ms
            while remaining > 0:
                step = min(1500.0, remaining)
                res = orig_wait(step)
                remaining -= step
                session.capture(page)
            return res

        orig_goto = page.goto

        def _wrapped_goto(url: str, *args: Any, **kwargs: Any) -> Any:
            session.update(message=f"Opening {str(url)[:90]}...", url=str(url))
            res = orig_goto(url, *args, **kwargs)
            session.capture(page, force=False)
            return res

        try:
            page.wait_for_timeout = _wrapped_wait
            page.goto = _wrapped_goto
        except Exception:
            pass

    def finish(self, status: str = "done", message: str = "Finished", page: Any = None) -> None:
        if page is not None:
            self.capture(page, status=status, message=message, force=True)
        else:
            self.update(status=status, message=message, force=True)
