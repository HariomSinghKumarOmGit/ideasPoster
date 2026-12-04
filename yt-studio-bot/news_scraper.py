#!/usr/bin/env python3
"""
Zero-API Indian & Global Juicy News Scraper + Psychology Ranker.

Collects breaking headlines across top English & Hindi Indian news outlets
plus logged-in Chrome social platforms (X, Reddit, Google News, custom sites),
clusters duplicate stories, scores stories using human-psychology engagement
signals (debate, regional/public stakes, shock/numbers, recency, multi-outlet
coverage), auto-exports a ready-to-paste Claude + Canva Pro prompt pack to
Google Drive / local folder, and optionally emails it for free.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import fcntl
import hashlib
import html
import json
import logging
import plistlib
import re
import smtplib
import subprocess
import sys
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
NEWS_CONFIG_PATH = BASE_DIR / "news_profiles.json"
NEWS_DATA_DIR = BASE_DIR / "news_data"
PROFILES_DIR = BASE_DIR / "profiles"
LOG_DIR = BASE_DIR / "logs"

LAUNCHD_PREFIX = "com.autohub.news"

CONFLICT_TRIGGERS = (
    "slam", "slams", "slammed", "clash", "clashes", "row", "controversy", "outrage",
    "uproar", "warn", "warning", "threat", "exposed", "expose", "scam", "arrest",
    "arrested", "raid", "ban", "banned", "suspend", "suspended", "boycott", "vs",
    "hits back", "attacks", "accuses", "furious", "shocking", "backlash", "debate",
    "supreme court", "high court", "verdict", "ultimatum", "crisis", "scandal",
    "विवाद", "हंगामा", "भड़के", "पलटवार", "टकराव", "खुलासा", "गिरफ्तार", "गिरफ्तारी",
    "बैन", "निलंबित", "घोटाला", "चेतावनी", "बड़ा फैसला", "सुप्रीम कोर्ट", "हाईकोर्ट",
    "छापा", "संसद", "बहिष्कार", "आक्रोश", "तनाव", "खतरा",
)

PUBLIC_STAKES_TRIGGERS = (
    "india", "modi", "rahul", "amit shah", "yogi", "kejriwal", "trump", "putin",
    "china", "pakistan", "usa", "election", "elections", "vote", "bjp", "congress",
    "aap", "sp", "parliament", "budget", "tax", "gst", "income tax", "rbi", "upi",
    "petrol", "diesel", "gold", "silver", "salary", "pension", "job", "jobs", "exam",
    "paper leak", "metro", "expressway", "toll", "challan", "police", "bulldozer",
    "uttar pradesh", "up", "delhi", "ncr", "noida", "lucknow", "haryana", "gurugram",
    "मोदी", "योगी", "राहुल", "अमित शाह", "केजरीवाल", "अखिलेश", "चुनाव", "लोकसभा",
    "विधानसभा", "भाजपा", "कांग्रेस", "सपा", "यूपी", "उत्तर प्रदेश", "दिल्ली", "एनसीआर",
    "नोएडा", "लखनऊ", "हरियाणा", "गुरुग्राम", "टैक्स", "महंगाई", "पेट्रोल", "सोना",
    "सैलरी", "पेंशन", "नौकरी", "भर्ती", "पेपर लीक", "मेट्रो", "एक्सप्रेसवे", "चालान",
    "पुलिस", "बुलडोजर", "योजना", "फ्री", "मुफ्त",
)

CURIOSITY_TRIGGERS = (
    "why", "how", "secret", "truth", "biggest", "first time", "shock", "viral",
    "must know", "changed", "rule", "rules", "new rule", "warning", "alert",
    "crore", "lakh", "billion", "million", "rs ", "₹", "%", "record", "massive",
    "क्यों", "कैसे", "सच", "सबसे बड़ा", "पहली बार", "वायरल", "चौंकाने", "नया नियम",
    "नियम", "अलर्ट", "करोड़", "लाख", "अरब", "बड़ा बदलाव", "रहस्य",
)

STOPWORDS = {
    "the", "a", "an", "in", "on", "at", "to", "for", "of", "and", "or", "is", "are",
    "was", "were", "with", "by", "from", "as", "that", "this", "it", "be", "has",
    "have", "will", "over", "after", "amid", "into", "says", "said", "over", "new",
    "के", "की", "का", "को", "में", "से", "पर", "ने", "है", "हैं", "था", "और", "या",
    "एक", "इस", "कर", "हुआ", "लिए", "गया", "गई", "कहा", "अब", "भी",
}


def setup_news_logging() -> logging.Logger:
    """Configure dedicated logger for News Scraper."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("news_scraper")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        fh = logging.FileHandler(LOG_DIR / "news_scraper.log", encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(fh)
        logger.addHandler(sh)
    return logger


def ensure_news_config() -> dict[str, Any]:
    """Ensure news_profiles.json and Chrome/export folders exist."""
    NEWS_DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    if NEWS_CONFIG_PATH.exists():
        with NEWS_CONFIG_PATH.open("r", encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = {"browser_channel": "chrome", "headless": False, "profiles": {}}

    for pid, pcfg in cfg.get("profiles", {}).items():
        pdir = Path(pcfg.get("profile_dir") or (PROFILES_DIR / pid)).expanduser()
        pdir.mkdir(parents=True, exist_ok=True)
        pcfg["profile_dir"] = str(pdir)
        exp = str(pcfg.get("export_folder") or "").strip()
        if exp:
            Path(exp).expanduser().mkdir(parents=True, exist_ok=True)
    return cfg


def load_news_config() -> dict[str, Any]:
    return ensure_news_config()


def save_news_config(config: dict[str, Any]) -> None:
    tmp = NEWS_CONFIG_PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    tmp.replace(NEWS_CONFIG_PATH)


@contextmanager
def _news_lock(profile_id: str) -> Iterator[None]:
    NEWS_DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = NEWS_DATA_DIR / f".{profile_id}.lock"
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _data_path(profile_id: str) -> Path:
    return NEWS_DATA_DIR / f"{profile_id}.json"


def _default_news_data() -> dict[str, Any]:
    return {
        "items": {},
        "dismissed_ids": [],
        "last_scraped_at": None,
        "last_scrape_summary": "",
        "last_export_path": "",
        "last_pack_text": "",
    }


def load_news_data(profile_id: str) -> dict[str, Any]:
    with _news_lock(profile_id):
        path = _data_path(profile_id)
        if not path.exists():
            return _default_news_data()
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return _default_news_data()
            for k, v in _default_news_data().items():
                data.setdefault(k, v if not isinstance(v, (dict, list)) else (dict(v) if isinstance(v, dict) else list(v)))
            return data
        except Exception:
            return _default_news_data()


def _write_news_data_unlocked(profile_id: str, data: dict[str, Any]) -> None:
    NEWS_DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = _data_path(profile_id)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp.replace(path)


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    txt = html.unescape(raw)
    if "<" in txt and ">" in txt:
        txt = BeautifulSoup(txt, "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", txt).strip()


def _story_tokens(title: str) -> set[str]:
    words = re.findall(r"[\w\u0900-\u097F]+", title.lower())
    return {w for w in words if len(w) > 2 and w not in STOPWORDS}


def _story_id_for(title: str, url: str) -> str:
    norm = re.sub(r"[^a-z0-9\u0900-\u097F]+", "", title.lower())[:64] or url.lower()
    return hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:14]


def _parse_pubdate(raw_date: str | None) -> tuple[float, str]:
    """Return (hours_old, human_age_label)."""
    if not raw_date:
        return 6.0, "Recent"
    s = raw_date.strip()
    dt: datetime | None = None
    try:
        dt = email.utils.parsedate_to_datetime(s)
    except Exception:
        pass
    if dt is None:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            pass
    if dt is None:
        return 6.0, "Recent"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    diff_sec = max(0.0, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds())
    hrs = diff_sec / 3600.0
    if hrs < 1.0:
        return hrs, f"{max(1, int(diff_sec // 60))}m ago"
    if hrs < 24.0:
        return hrs, f"{int(hrs)}h ago"
    days = int(hrs // 24)
    return hrs, f"{days}d ago"


def _is_valid_news_image_url(url: str | None) -> bool:
    """Filter out tracking pixels, logos, icons, and non-HTTP image URLs."""
    if not url:
        return False
    u = str(url).strip()
    if not u.startswith(("http://", "https://")):
        return False
    low = u.lower()
    bad_tokens = (
        "1x1", "pixel", "spacer", "blank.", "favicon", ".svg", "sprite",
        "doubleclick", "googlesyndication", "sb.scorecardresearch",
        "avatar", "emoji", "badge", "button", "placeholder",
        "/logo", "site-logo", "brand-logo", "default-thumb", "apple-touch-icon",
    )
    if any(tok in low for tok in bad_tokens):
        return False
    return True


def _extract_img_from_html_fragment(fragment: str | None, base_url: str = "") -> str:
    if not fragment or "<img" not in fragment.lower():
        return ""
    try:
        frag_soup = BeautifulSoup(fragment, "html.parser")
        for img in frag_soup.find_all("img"):
            for attr in ("src", "data-src", "data-lazy-src", "data-original"):
                cand = str(img.get(attr) or "").strip()
                if cand.startswith("//"):
                    cand = "https:" + cand
                elif cand.startswith("/") and base_url:
                    cand = urljoin(base_url, cand)
                if _is_valid_news_image_url(cand):
                    return cand
    except Exception:
        pass
    return ""


def _extract_xml_item_image(item_el: ET.Element, base_url: str = "") -> str:
    """Extract highest-priority image URL from RSS/Atom XML item."""
    media_ns = "{http://search.yahoo.com/mrss/}"
    content_ns = "{http://purl.org/rss/1.0/modules/content/}"
    atom_ns = "{http://www.w3.org/2005/Atom}"

    candidates: list[str] = []

    for tag in (f"{media_ns}content", f"{media_ns}thumbnail"):
        for el in item_el.findall(f".//{tag}"):
            u = str(el.attrib.get("url") or "").strip()
            if u:
                candidates.append(u)

    for enc in item_el.findall(".//enclosure"):
        etype = str(enc.attrib.get("type") or "").lower()
        u = str(enc.attrib.get("url") or "").strip()
        if u and ("image" in etype or any(u.lower().split("?")[0].endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp"))):
            candidates.append(u)

    for link_el in item_el.findall(f".//{atom_ns}link"):
        rel = str(link_el.attrib.get("rel") or "").lower()
        ltype = str(link_el.attrib.get("type") or "").lower()
        u = str(link_el.attrib.get("href") or "").strip()
        if u and (rel == "enclosure" or "image" in ltype):
            candidates.append(u)

    for img_el in item_el.findall(".//image"):
        u = (img_el.findtext("url") or img_el.text or "").strip()
        if u:
            candidates.append(u)

    for tag in ("description", f"{content_ns}encoded", f"{atom_ns}summary", f"{atom_ns}content"):
        frag = item_el.findtext(tag)
        u = _extract_img_from_html_fragment(frag, base_url=base_url)
        if u:
            candidates.append(u)

    for cand in candidates:
        if cand.startswith("//"):
            cand = "https:" + cand
        elif cand.startswith("/") and base_url:
            cand = urljoin(base_url, cand)
        if _is_valid_news_image_url(cand):
            return cand
    return ""


def _resolve_article_og_image(article_url: str, timeout: float = 8.0) -> str:
    """Fetch article page (following redirects) and extract og:image / twitter:image / hero img."""
    if not article_url or not article_url.startswith(("http://", "https://")):
        return ""
    try:
        resp = requests.get(
            article_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=timeout,
            allow_redirects=True,
        )
        if resp.status_code != 200 or not resp.text:
            return ""
        final_url = resp.url or article_url
        # Skip Google News wrapper pages that didn't redirect via HTTP
        if "news.google.com" in urlparse(final_url).netloc.lower():
            return ""
        soup = BeautifulSoup(resp.text[:250000], "html.parser")
        meta_keys = (
            ("property", "og:image:secure_url"),
            ("property", "og:image"),
            ("name", "twitter:image:src"),
            ("name", "twitter:image"),
            ("itemprop", "image"),
        )
        for attr_name, attr_val in meta_keys:
            tag = soup.find("meta", attrs={attr_name: attr_val})
            if tag and tag.get("content"):
                cand = urljoin(final_url, str(tag["content"]).strip())
                if _is_valid_news_image_url(cand):
                    return cand
        link_img = soup.find("link", attrs={"rel": "image_src"})
        if link_img and link_img.get("href"):
            cand = urljoin(final_url, str(link_img["href"]).strip())
            if _is_valid_news_image_url(cand):
                return cand
        for img in soup.select("article img, main img, figure img")[:10]:
            for attr in ("src", "data-src", "data-original"):
                raw = str(img.get(attr) or "").strip()
                if not raw:
                    continue
                cand = urljoin(final_url, raw)
                if _is_valid_news_image_url(cand):
                    return cand
    except Exception:
        return ""
    return ""


def _enrich_story_images(stories: list[dict[str, Any]], max_fetch: int = 18) -> None:
    """Concurrently resolve og:image for top stories missing an RSS/social image."""
    targets = [st for st in stories[:max_fetch] if not _is_valid_news_image_url(st.get("image_url"))]
    if not targets:
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        future_map = {pool.submit(_resolve_article_og_image, st["url"]): st for st in targets}
        for fut in concurrent.futures.as_completed(future_map):
            st = future_map[fut]
            try:
                img = fut.result()
                if img:
                    st["image_url"] = img
                    cands = st.setdefault("image_candidates", [])
                    if img not in cands:
                        cands.append(img)
            except Exception:
                pass


def _fetch_single_feed(source_cfg: dict[str, str]) -> list[dict[str, Any]]:
    """Fetch RSS/Atom feed (or HTML headlines fallback) from one website."""
    name = str(source_cfg.get("name") or source_cfg.get("url") or "News").strip()
    url = str(source_cfg.get("url") or "").strip()
    if not url:
        return []
    out: list[dict[str, Any]] = []
    try:
        resp = requests.get(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept": "application/rss+xml, application/xml, text/xml, text/html;q=0.9",
            },
            timeout=12,
        )
        if resp.status_code != 200 or not resp.content:
            return []

        content_bytes = resp.content
        items_parsed: list[dict[str, str]] = []

        # 1) Try standard XML RSS/Atom
        try:
            root = ET.fromstring(content_bytes)
            rss_items = root.findall(".//item")
            if rss_items:
                for it in rss_items[:30]:
                    items_parsed.append(
                        {
                            "title": it.findtext("title") or "",
                            "link": it.findtext("link") or "",
                            "summary": it.findtext("description") or "",
                            "pub": it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date") or "",
                            "image_url": _extract_xml_item_image(it, base_url=url),
                        }
                    )
            else:
                ns = "{http://www.w3.org/2005/Atom}"
                for entry in root.findall(f".//{ns}entry")[:30]:
                    link_el = entry.find(f"{ns}link")
                    href = link_el.attrib.get("href", "") if link_el is not None else ""
                    items_parsed.append(
                        {
                            "title": entry.findtext(f"{ns}title") or "",
                            "link": href,
                            "summary": entry.findtext(f"{ns}summary") or entry.findtext(f"{ns}content") or "",
                            "pub": entry.findtext(f"{ns}updated") or entry.findtext(f"{ns}published") or "",
                            "image_url": _extract_xml_item_image(entry, base_url=url),
                        }
                    )
        except ET.ParseError:
            # 2) BeautifulSoup fallback for slightly malformed XML or direct HTML pages
            soup = BeautifulSoup(content_bytes, "html.parser")
            rss_tags = soup.find_all("item")
            if rss_tags:
                for it in rss_tags[:30]:
                    bs_img = ""
                    for mtag in it.find_all(["media:content", "media:thumbnail", "enclosure"]):
                        cand = str(mtag.get("url") or "").strip()
                        if _is_valid_news_image_url(cand):
                            bs_img = cand
                            break
                    desc_txt = it.find("description").get_text(" ", strip=True) if it.find("description") else ""
                    if not bs_img and it.find("description"):
                        bs_img = _extract_img_from_html_fragment(str(it.find("description")), base_url=url)
                    items_parsed.append(
                        {
                            "title": (it.find("title").get_text(strip=True) if it.find("title") else ""),
                            "link": (it.find("link").get_text(strip=True) if it.find("link") else ""),
                            "summary": desc_txt,
                            "pub": (it.find("pubdate").get_text(strip=True) if it.find("pubdate") else ""),
                            "image_url": bs_img,
                        }
                    )
            else:
                for a in soup.select("article a, h2 a, h3 a, a[href]")[:45]:
                    t = _clean_text(a.get_text(" ", strip=True))
                    href = str(a.get("href") or "").strip()
                    if len(t) >= 28 and href.startswith(("http://", "https://", "/")):
                        if href.startswith("/"):
                            href = urljoin(url, href)
                        bs_img = ""
                        parent = a.find_parent("article") or a.parent
                        if parent:
                            bs_img = _extract_img_from_html_fragment(str(parent), base_url=url)
                        items_parsed.append({"title": t, "link": href, "summary": "", "pub": "", "image_url": bs_img})

        for row in items_parsed:
            title = _clean_text(row["title"])
            link = str(row["link"] or "").strip()
            if len(title) < 15 or not link:
                continue
            hrs_old, age_label = _parse_pubdate(row["pub"])
            summary = _clean_text(row["summary"])[:360]
            img_u = str(row.get("image_url") or "").strip()
            out.append(
                {
                    "title": title,
                    "summary": summary,
                    "url": link,
                    "source": name,
                    "platform": "website",
                    "hours_old": hrs_old,
                    "age_label": age_label,
                    "engagement_hint": 0,
                    "image_url": img_u if _is_valid_news_image_url(img_u) else "",
                }
            )
    except Exception:
        return []
    return out


_EXTRACT_SOCIAL_NEWS_JS = r"""
(pageUrl) => {
  const out = [];
  const host = location.hostname.toLowerCase();

  if (host.includes('x.com') || host.includes('twitter.com')) {
    const tweets = Array.from(document.querySelectorAll('article[data-testid="tweet"], article'));
    for (const tw of tweets.slice(0, 35)) {
      const txtEl = tw.querySelector('[data-testid="tweetText"]');
      const text = (txtEl?.innerText || '').trim().replace(/\s+/g, ' ');
      if (text.length < 25) continue;
      const userEl = tw.querySelector('[data-testid="User-Name"]');
      const author = (userEl?.innerText || '').split('\n').slice(0, 2).join(' ').trim();
      const statusLink = tw.querySelector('a[href*="/status/"]');
      const href = statusLink ? statusLink.href : pageUrl;
      const metrics = Array.from(tw.querySelectorAll('[data-testid="like"], [data-testid="retweet"], [data-testid="reply"]'))
        .map(el => el.getAttribute('aria-label') || el.innerText || '')
        .join(' ');
      let eng = 0;
      const nums = metrics.match(/\b(\d+(?:\.\d+)?)\s*([KkMm])?\b/g) || [];
      for (const n of nums) {
        const m = n.match(/(\d+(?:\.\d+)?)\s*([KkMm])?/);
        if (!m) continue;
        let v = parseFloat(m[1]);
        if (m[2] && m[2].toLowerCase() === 'k') v *= 1000;
        if (m[2] && m[2].toLowerCase() === 'm') v *= 1000000;
        eng += v;
      }
      const imgEl = tw.querySelector('[data-testid="tweetPhoto"] img, img[src*="pbs.twimg.com/media"], video[poster]');
      const imgUrl = imgEl ? (imgEl.getAttribute('src') || imgEl.getAttribute('poster') || '') : '';
      out.push({
        title: text.slice(0, 220),
        summary: text.length > 220 ? text : '',
        url: href,
        source: author ? ('X · ' + author) : 'X (Twitter)',
        platform: 'x',
        engagement_hint: Math.round(eng),
        image_url: imgUrl,
      });
    }
    return out;
  }

  if (host.includes('reddit.com')) {
    const posts = Array.from(document.querySelectorAll('shreddit-post, [data-testid="post-container"], article'));
    for (const p of posts.slice(0, 30)) {
      const title = (p.getAttribute('post-title') || p.querySelector('a[slot="title"], h3')?.innerText || '').trim();
      if (title.length < 20) continue;
      const permalink = p.getAttribute('permalink') || p.querySelector('a[slot="title"], a[href*="/comments/"]')?.getAttribute('href') || '';
      const fullUrl = permalink.startsWith('http') ? permalink : (permalink ? 'https://www.reddit.com' + permalink : pageUrl);
      const scoreAttr = parseInt(p.getAttribute('score') || '0', 10) || 0;
      const sub = p.getAttribute('subreddit-prefixed-name') || 'Reddit';
      const imgEl = p.querySelector('img[src*="redd.it"], img[src*="redditmedia"], shreddit-media-lightbox-listener img');
      const imgUrl = imgEl ? (imgEl.getAttribute('src') || '') : '';
      out.push({
        title,
        summary: '',
        url: fullUrl,
        source: sub,
        platform: 'reddit',
        engagement_hint: scoreAttr,
        image_url: imgUrl,
      });
    }
    return out;
  }

  // Generic news portal / Google News / logged-in website
  const links = Array.from(document.querySelectorAll('article a, main h2 a, main h3 a, h3 a, h2 a, a[href*="/articles/"]'));
  const seen = new Set();
  for (const a of links) {
    const title = (a.innerText || a.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ');
    const href = a.href || '';
    if (title.length < 28 || !href.startsWith('http') || seen.has(title)) continue;
    seen.add(title);
    const parent = a.closest('article') || a.parentElement;
    const imgEl = parent ? parent.querySelector('img') : null;
    const imgUrl = imgEl ? (imgEl.currentSrc || imgEl.src || '') : '';
    out.push({
      title: title.slice(0, 220),
      summary: '',
      url: href,
      source: host.replace(/^www\./, ''),
      platform: 'chrome_web',
      engagement_hint: 0,
      image_url: imgUrl,
    });
    if (out.length >= 25) break;
  }
  return out;
}
"""


def collect_chrome_social_news(
    profile_id: str,
    pcfg: dict[str, Any],
    browser_channel: str,
    headless: bool,
    logger: logging.Logger,
) -> list[dict[str, Any]]:
    """Use the profile's persistent Chrome session to scrape X, Reddit & logged-in news sites."""
    urls = [str(u).strip() for u in pcfg.get("social_urls", []) if str(u).strip()]
    if not urls:
        return []
    from playwright.sync_api import sync_playwright

    profile_dir = Path(pcfg["profile_dir"]).expanduser()
    profile_dir.mkdir(parents=True, exist_ok=True)
    collected: list[dict[str, Any]] = []

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel=browser_channel,
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
            viewport={"width": 1360, "height": 900},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            for url in urls[:6]:
                try:
                    logger.info("[%s] Chrome scraping: %s", profile_id, url)
                    page.goto(url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(2800)
                    if "x.com/i/flow/login" in page.url or "twitter.com/i/flow/login" in page.url:
                        logger.warning("[%s] X requires login — click 'Open Chrome Profile' to sign in once.", profile_id)
                        continue
                    for _ in range(2):
                        page.evaluate("window.scrollBy(0, 1200)")
                        page.wait_for_timeout(1000)
                    items = page.evaluate(_EXTRACT_SOCIAL_NEWS_JS, url)
                    logger.info("[%s] Chrome scraped %d item(s) from %s", profile_id, len(items), url)
                    for it in items:
                        it.setdefault("hours_old", 3.0)
                        it.setdefault("age_label", "Fresh")
                        collected.append(it)
                except Exception as exc:
                    logger.warning("[%s] Chrome scrape skipped %s: %s", profile_id, url, exc)
        finally:
            ctx.close()
    return collected


def score_and_cluster_stories(
    raw_items: list[dict[str, Any]],
    language: str,
) -> list[dict[str, Any]]:
    """Cluster duplicate stories across outlets & score with psychological triggers."""
    clusters: list[dict[str, Any]] = []

    for item in raw_items:
        title = item["title"]
        tokens = _story_tokens(title)
        if not tokens:
            continue

        matched_cluster = None
        for cl in clusters:
            cl_tokens = cl["_tokens"]
            overlap = len(tokens & cl_tokens)
            union = len(tokens | cl_tokens)
            if union > 0 and (overlap / union >= 0.38 or overlap >= 4):
                matched_cluster = cl
                break

        if matched_cluster:
            if item["source"] not in matched_cluster["sources"]:
                matched_cluster["sources"].append(item["source"])
            if len(item.get("summary", "")) > len(matched_cluster.get("summary", "")):
                matched_cluster["summary"] = item["summary"]
            matched_cluster["hours_old"] = min(matched_cluster["hours_old"], float(item.get("hours_old", 6.0)))
            matched_cluster["engagement_hint"] = max(matched_cluster["engagement_hint"], int(item.get("engagement_hint", 0)))
            cand_img = str(item.get("image_url") or "").strip()
            if _is_valid_news_image_url(cand_img):
                if cand_img not in matched_cluster["image_candidates"]:
                    matched_cluster["image_candidates"].append(cand_img)
                if not matched_cluster.get("image_url"):
                    matched_cluster["image_url"] = cand_img
        else:
            cand_img = str(item.get("image_url") or "").strip()
            valid_img = cand_img if _is_valid_news_image_url(cand_img) else ""
            clusters.append(
                {
                    "_tokens": tokens,
                    "story_id": _story_id_for(title, item["url"]),
                    "title": title,
                    "summary": item.get("summary", ""),
                    "url": item["url"],
                    "primary_source": item["source"],
                    "sources": [item["source"]],
                    "platform": item.get("platform", "website"),
                    "hours_old": float(item.get("hours_old", 6.0)),
                    "age_label": item.get("age_label", "Recent"),
                    "engagement_hint": int(item.get("engagement_hint", 0)),
                    "image_url": valid_img,
                    "image_candidates": [valid_img] if valid_img else [],
                }
            )

    scored: list[dict[str, Any]] = []
    for cl in clusters:
        cl.pop("_tokens", None)
        text = f"{cl['title']} {cl.get('summary', '')}".lower()
        tags: list[str] = []

        coverage = len(cl["sources"])
        score = 22.0

        # 1) Multi-outlet consensus trend
        if coverage >= 4:
            score += 28
            tags.append(f"Breaking ({coverage} outlets)")
        elif coverage >= 2:
            score += 16
            tags.append(f"Trending ({coverage} outlets)")

        # 2) Conflict / Controversy / Debate
        conflict_hits = sum(1 for kw in CONFLICT_TRIGGERS if kw in text)
        if conflict_hits:
            score += min(24, conflict_hits * 9)
            tags.append("High Debate" if language == "en" else "बड़ी बहस / विवाद")

        # 3) Public / Political / Regional Stakes
        stake_hits = sum(1 for kw in PUBLIC_STAKES_TRIGGERS if kw in text)
        if stake_hits:
            score += min(20, stake_hits * 6)
            tags.append("Public & Politics" if language == "en" else "यूपी/दिल्ली/जनता मुद्दा")

        # 4) Curiosity / Numbers / Shock
        curiosity_hits = sum(1 for kw in CURIOSITY_TRIGGERS if kw in text) + (1 if re.search(r"\d+", text) else 0)
        if curiosity_hits:
            score += min(16, curiosity_hits * 5)
            tags.append("Curiosity / Numbers" if language == "en" else "चौंकाने वाले आंकड़े")

        # 5) Recency boost
        hrs = cl["hours_old"]
        if hrs <= 3:
            score += 14
        elif hrs <= 8:
            score += 9
        elif hrs <= 24:
            score += 4

        # 6) Social engagement boost (X likes / Reddit upvotes)
        eng = cl["engagement_hint"]
        if eng >= 5000:
            score += 15
            tags.append("Viral on Social")
        elif eng >= 500:
            score += 9
            tags.append("Active Discussion")

        final_score = int(round(min(100, max(15, score))))
        if not tags:
            tags.append("Breaking Headline" if language == "en" else "ताज़ा खबर")

        if language == "hi":
            hook_angle = (
                f"बड़ी खबर ({', '.join(tags[:2])}): 'क्या आप जानते हैं?' स्टाइल में बोल्ड 6-सेकंड न्यूज़ रील बनाएं"
            )
            debate_prompt = "इस पर आपकी क्या राय है? कमेंट में 'हां' या 'ना' लिखें!"
        else:
            hook_angle = (
                f"Juicy Hook ({', '.join(tags[:2])}): Bold 3-line headline + high-contrast reaction slide"
            )
            debate_prompt = "Agree or disagree with this? Drop your take in comments!"

        scored.append(
            {
                **cl,
                "coverage_count": coverage,
                "psychology_score": final_score,
                "psychology_tags": tags[:4],
                "hook_angle": hook_angle,
                "debate_prompt": debate_prompt,
                "status": "unattended",
                "scraped_at": datetime.now().isoformat(timespec="seconds"),
                "approved_at": None,
            }
        )

    scored.sort(key=lambda x: (x["psychology_score"], x["coverage_count"], -x["hours_old"]), reverse=True)
    return scored


def build_claude_canva_pack(profile_name: str, language: str, stories: list[dict[str, Any]]) -> str:
    """Format top stories into a zero-API Claude + Canva Pro ready text pack."""
    today = datetime.now().strftime("%Y-%m-%d %H:%M")
    lang_label = "ENGLISH (Indian & Global Juicy News)" if language == "en" else "HINDI (UP, Delhi, Haryana & India Juicy News)"

    lines = [
        f"============================================================",
        f"CLAUDE + CANVA PRO DAILY NEWS REEL PACK — {lang_label}",
        f"Profile: {profile_name} | Generated: {today} | Stories: {len(stories)}",
        f"============================================================",
        "",
        "PROMPT FOR CLAUDE (Paste everything below into Claude with Canva connected):",
        "Turn each numbered story below into a high-interaction 9:16 portrait Instagram Reel image in Canva Pro (1080x1920):",
        "- Top kicker badge (BREAKING / BIG IMPACT / DEBATE)",
        "- Short punchy 6-9 word headline optimized for curiosity & stop-scrolling",
        "- 1-sentence sharp context subtitle + bottom comment debate question",
        "- Export all slides as PNG/JPG into my Canva Images Watch Folder.",
        "",
        "------------------------------------------------------------",
        "",
    ]

    for idx, st in enumerate(stories, 1):
        lines.extend(
            [
                f"{idx}. [{st['psychology_score']}/100] {st['title']}",
                f"   Triggers: {', '.join(st.get('psychology_tags', []))}",
                f"   Sources ({st['coverage_count']}): {', '.join(st.get('sources', [])[:4])} ({st.get('age_label', 'Recent')})",
                f"   Summary: {st.get('summary') or 'Use headline & source angle for crisp 2-line caption.'}",
                f"   Visual Hook: {st.get('hook_angle', '')}",
                f"   Comment CTA: {st.get('debate_prompt', '')}",
                f"   Image: {st.get('image_url') or 'No direct image found'}",
                f"   Link: {st['url']}",
                "",
            ]
        )

    return "\n".join(lines)


def send_free_email(
    pcfg: dict[str, Any],
    subject: str,
    body_text: str,
    attachment_path: Path | None,
    logger: logging.Logger,
) -> bool:
    """Send daily text pack for free via macOS Mail.app or Gmail SMTP App Password."""
    if not pcfg.get("email_enabled"):
        return False
    recipient = str(pcfg.get("email_to") or "").strip()
    if not recipient:
        logger.warning("Email enabled but recipient address is empty.")
        return False

    method = str(pcfg.get("email_method") or "apple_mail").lower()
    if method == "gmail_smtp":
        sender = str(pcfg.get("gmail_sender") or "").strip()
        app_pw = str(pcfg.get("gmail_app_password") or "").strip()
        if not sender or not app_pw:
            logger.warning("Gmail SMTP selected but gmail_sender or gmail_app_password is empty.")
            return False
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = recipient
        msg.set_content(body_text)
        if attachment_path and attachment_path.exists():
            msg.add_attachment(
                attachment_path.read_bytes(),
                maintype="text",
                subtype="plain",
                filename=attachment_path.name,
            )
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
            smtp.login(sender, app_pw)
            smtp.send_message(msg)
        logger.info("Sent free Gmail SMTP pack to %s", recipient)
        return True

    # Default: macOS Mail.app via AppleScript (completely free, uses signed-in Mail)
    esc_subj = subject.replace("\\", "\\\\").replace('"', '\\"')
    esc_rec = recipient.replace("\\", "\\\\").replace('"', '\\"')
    esc_body = body_text[:18000].replace("\\", "\\\\").replace('"', '\\"')
    attach_block = ""
    if attachment_path and attachment_path.exists():
        esc_file = str(attachment_path).replace("\\", "\\\\").replace('"', '\\"')
        attach_block = f'make new attachment with properties {{file name:POSIX file "{esc_file}"}} at after the last paragraph'

    script = f'''
    tell application "Mail"
      set newMsg to make new outgoing message with properties {{subject:"{esc_subj}", content:"{esc_body}", visible:false}}
      tell newMsg
        make new to recipient at end of to recipients with properties {{address:"{esc_rec}"}}
        {attach_block}
        send
      end tell
    end tell
    '''
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, check=False)
    if res.returncode == 0:
        logger.info("Sent email via macOS Mail.app to %s", recipient)
        return True
    logger.warning("macOS Mail send failed (%s). Set up Mail.app or switch to Gmail App Password.", res.stderr.strip())
    return False


def run_news_scrape(profile_id: str, logger: logging.Logger | None = None) -> dict[str, Any]:
    """Run full News scrape for one News profile (websites + Chrome social + export + optional free email)."""
    log = logger or setup_news_logging()
    cfg = load_news_config()
    profiles = cfg.get("profiles", {})
    if profile_id not in profiles:
        raise ValueError(f"Unknown news profile '{profile_id}'")

    pcfg = profiles[profile_id]
    lang = str(pcfg.get("language") or "en")
    top_count = max(5, min(40, int(pcfg.get("top_count", 12))))

    existing_data = load_news_data(profile_id)
    dismissed = set(existing_data.get("dismissed_ids", []))
    existing_items = existing_data.get("items", {})

    raw_items: list[dict[str, Any]] = []
    if pcfg.get("scrape_websites", True):
        websites = pcfg.get("websites", [])
        log.info("[%s] Fetching %d news website feed(s)...", profile_id, len(websites))
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_fetch_single_feed, w) for w in websites]
            for fut in concurrent.futures.as_completed(futs):
                try:
                    raw_items.extend(fut.result())
                except Exception:
                    pass
        log.info("[%s] Websites yielded %d raw item(s).", profile_id, len(raw_items))

    if pcfg.get("scrape_chrome_social", True):
        social_items = collect_chrome_social_news(
            profile_id=profile_id,
            pcfg=pcfg,
            browser_channel=cfg.get("browser_channel", "chrome"),
            headless=bool(cfg.get("headless", False)),
            logger=log,
        )
        raw_items.extend(social_items)

    ranked = score_and_cluster_stories(raw_items, language=lang)
    filtered = [
        st for st in ranked
        if st["story_id"] not in dismissed
        and not (st["story_id"] in existing_items and existing_items[st["story_id"]].get("status") == "approved")
    ]

    # Topic-diversity pass: cap dominant breaking topic to at most 3 slots when alternatives exist
    selected: list[dict[str, Any]] = []
    overflow: list[dict[str, Any]] = []
    anchor_counts: dict[str, int] = {}
    generic_words = STOPWORDS | {"india", "indian", "delhi", "news", "live", "updates", "report", "bjp", "congress", "modi", "rahul", "भारत", "मोदी", "राहुल", "संसद", "दिल्ली", "यूपी", "सरकार"}
    for st in filtered:
        toks = [w for w in _story_tokens(st["title"]) if w not in generic_words and len(w) >= 5]
        if any(anchor_counts.get(w, 0) >= 3 for w in toks):
            overflow.append(st)
            continue
        selected.append(st)
        for w in toks:
            anchor_counts[w] = anchor_counts.get(w, 0) + 1
        if len(selected) >= top_count:
            break
    if len(selected) < top_count:
        selected.extend(overflow[: top_count - len(selected)])

    log.info("[%s] Enriching article images for top %d stories...", profile_id, len(selected))
    _enrich_story_images(selected, max_fetch=len(selected))

    pack_text = build_claude_canva_pack(pcfg.get("name", profile_id), lang, selected)
    export_path_str = ""
    if pcfg.get("auto_export_file", True) and str(pcfg.get("export_folder") or "").strip():
        exp_dir = Path(str(pcfg["export_folder"])).expanduser()
        exp_dir.mkdir(parents=True, exist_ok=True)
        date_tag = datetime.now().strftime("%Y-%m-%d")
        dated_file = exp_dir / f"{profile_id}_{date_tag}.txt"
        latest_file = exp_dir / f"{profile_id}_latest.txt"
        json_file = exp_dir / f"{profile_id}_latest.json"
        dated_file.write_text(pack_text, encoding="utf-8")
        latest_file.write_text(pack_text, encoding="utf-8")
        json_file.write_text(json.dumps(selected, indent=2, ensure_ascii=False), encoding="utf-8")
        export_path_str = str(latest_file)
        log.info("[%s] Auto-saved Claude + Canva pack to %s", profile_id, latest_file)

        if pcfg.get("email_enabled"):
            subj = f"[AutoHub News] {pcfg.get('name', profile_id)} ({date_tag}) — Top {len(selected)}"
            send_free_email(pcfg, subj, pack_text, dated_file, log)

    now_iso = datetime.now().isoformat(timespec="seconds")
    summary = f"Extracted top {len(selected)} juicy stories at {datetime.now().strftime('%H:%M')}."

    with _news_lock(profile_id):
        path = _data_path(profile_id)
        data = _default_news_data()
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = _default_news_data()
        data.setdefault("items", {})
        data.setdefault("dismissed_ids", [])

        for st in selected:
            sid = st["story_id"]
            if sid in set(data["dismissed_ids"]):
                continue
            prev = data["items"].get(sid)
            if prev and prev.get("status") == "approved":
                continue
            data["items"][sid] = st

        data["last_scraped_at"] = now_iso
        data["last_scrape_summary"] = summary
        data["last_export_path"] = export_path_str
        data["last_pack_text"] = pack_text
        _write_news_data_unlocked(profile_id, data)

    log.info("[%s] Finished: %s", profile_id, summary)
    return {"profile_id": profile_id, "added": len(selected), "summary": summary, "export_path": export_path_str}


def set_news_item_status(profile_id: str, story_id: str, action: str) -> dict[str, Any]:
    with _news_lock(profile_id):
        path = _data_path(profile_id)
        data = _default_news_data()
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        items = data.setdefault("items", {})
        dismissed = data.setdefault("dismissed_ids", [])

        if action == "approve":
            if story_id not in items:
                raise KeyError(f"Story '{story_id}' not found")
            items[story_id]["status"] = "approved"
            items[story_id]["approved_at"] = datetime.now().isoformat(timespec="seconds")
        elif action == "unattend":
            if story_id not in items:
                raise KeyError(f"Story '{story_id}' not found")
            items[story_id]["status"] = "unattended"
            items[story_id]["approved_at"] = None
        elif action == "dismiss":
            items.pop(story_id, None)
            if story_id not in dismissed:
                dismissed.append(story_id)
        else:
            raise ValueError(f"Unknown news item action '{action}'")

        _write_news_data_unlocked(profile_id, data)
        return {"ok": True, "action": action, "story_id": story_id}


def clear_news_items(profile_id: str, scope: str) -> dict[str, Any]:
    with _news_lock(profile_id):
        path = _data_path(profile_id)
        data = _default_news_data()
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
        elif scope == "dismissed":
            removed = len(data.get("dismissed_ids", []))
            data["dismissed_ids"] = []
        else:
            raise ValueError(f"Unknown clear scope '{scope}'")
        _write_news_data_unlocked(profile_id, data)
        return {"ok": True, "scope": scope, "removed": removed}


def plist_path_for_news(profile_id: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_PREFIX}.{profile_id}.plist"


def install_news_schedules(profile_ids: list[str], config: dict[str, Any], logger: logging.Logger) -> None:
    launch_dir = Path.home() / "Library" / "LaunchAgents"
    launch_dir.mkdir(parents=True, exist_ok=True)
    for pid in profile_ids:
        pcfg = config["profiles"][pid]
        hour, minute = map(int, str(pcfg.get("schedule_time", "07:00")).split(":"))
        label = f"{LAUNCHD_PREFIX}.{pid}"
        plist_path = plist_path_for_news(pid)
        plist_data = {
            "Label": label,
            "ProgramArguments": [
                sys.executable,
                str(BASE_DIR / "news_scraper.py"),
                "--scrape",
                "--profile",
                pid,
            ],
            "WorkingDirectory": str(BASE_DIR),
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "StandardOutPath": str(LOG_DIR / f"launchd_news_{pid}.out.log"),
            "StandardErrorPath": str(LOG_DIR / f"launchd_news_{pid}.err.log"),
            "RunAtLoad": False,
        }
        with plist_path.open("wb") as f:
            plistlib.dump(plist_data, f)
        subprocess.run(["launchctl", "unload", str(plist_path)], check=False, capture_output=True)
        subprocess.run(["launchctl", "load", str(plist_path)], check=False, capture_output=True)
        logger.info("Installed daily news schedule for %s at %02d:%02d", pid, hour, minute)


def uninstall_news_schedules(profile_ids: list[str], logger: logging.Logger) -> None:
    for pid in profile_ids:
        plist_path = plist_path_for_news(pid)
        if plist_path.exists():
            subprocess.run(["launchctl", "unload", str(plist_path)], check=False, capture_output=True)
            plist_path.unlink(missing_ok=True)
            logger.info("Removed daily news schedule for %s", pid)


def main() -> int:
    parser = argparse.ArgumentParser(description="Indian & Global Juicy News Scraper")
    parser.add_argument("--scrape", action="store_true", help="Run news extraction")
    parser.add_argument("--profile", type=str, help="News profile ID")
    parser.add_argument("--all", action="store_true", help="Run all news profiles")
    args = parser.parse_args()

    logger = setup_news_logging()
    cfg = load_news_config()
    profiles = cfg.get("profiles", {})

    if args.scrape:
        targets = list(profiles.keys()) if args.all else ([args.profile] if args.profile else [])
        if not targets or any(t not in profiles for t in targets):
            print("Provide valid --profile <id> or --all", file=sys.stderr)
            return 1
        for pid in targets:
            run_news_scrape(pid, logger)
        return 0

    for pid, pcfg in profiles.items():
        data = load_news_data(pid)
        print(f"{pid} ({pcfg.get('name')}): {len(data.get('items', {}))} stored")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
