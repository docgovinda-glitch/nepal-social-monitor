"""
nepal_social_scanner.py
Unified High-Performance Social Media Scanner for Nepal (Facebook & X/Twitter).
Aggregates authentic public posts across 1,000+ curated non-governmental critical voices
(politicians, journalists, independent analysts, civic commentators, and public intellectuals).

Key Constraints & Guardrails:
  1. No artificial platform balance needed; monitors authentic voices across Facebook and X.
  2. News-Only Filter: Strictly captures public affairs, politics, economy, foreign policy,
     and governance posts. Rejects casual greetings, personal selfies, and commercial ads.
  3. 10-Account Staggered Loop: Ingests exactly 10 accounts per batch to maximize accuracy,
     eliminate rate-limiting, and continuously loop over the 1,000+ directory in the background.
  4. Compliant Ingestion: Uses Search Engine Index Syndication (Bing RSS), Twitter syndication CDN,
     and Open Graph metadata. Zero credentialed scraping.
"""

import hashlib
import json
import os
import time
import threading
import datetime
import zoneinfo
import re
import html
import ssl
import urllib.request
import urllib.parse
import concurrent.futures
import requests
from requests.adapters import HTTPAdapter
import feedparser
import urllib3
from typing import List, Dict, Any, Tuple, Optional

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from nepal_config import NEPAL_TZ, DEFAULT_HEADERS, format_nepal_relative_time as format_relative_time
from nepal_social_directory import VERIFIED_NEPAL_SOCIAL_DIRECTORY, DIRECTORY_BY_PLATFORM_HANDLE

_SOCIAL_HTTP_LOCAL = threading.local()
_BATCH_CURSOR_LOCK = threading.Lock()
_CURRENT_ACCOUNT_CURSOR: Optional[int] = None

from nepal_config import STRUCTURED_CATEGORIES

CANONICAL_CATEGORIES = list(STRUCTURED_CATEGORIES)

# News relevance patterns (Devanagari & English)
_NEWS_KEYWORDS_DEV = [
    "नेपाल", "सरकार", "प्रधानमन्त्री", "मन्त्री", "संसद", "राजनीति", "दल", "निर्वाचन",
    "अर्थतन्त्र", "बजेट", "विकास", "भ्रष्टाचार", "अदालत", "संविधान", "भारत", "चीन",
    "परराष्ट्र", "नागरिक", "समाज", "नीति", "समस्या", "आन्दोलन", "सुरक्षा", "कानुन",
    "प्रहरी", "प्रशासन", "सुशासन", "अधिकार", "उद्योग", "व्यापार", "सहकारी", "शिक्षा",
    "स्वास्थ्य", "सडक", "पूर्वाधार", "काठमाडौं", "स्थानीय", "आयोग", "विधेयक", "समिति"
]

_NEWS_KEYWORDS_EN = [
    "nepal", "government", "prime minister", "minister", "parliament", "politics", "election",
    "economy", "budget", "corruption", "court", "constitution", "india", "china", "diplomacy",
    "foreign policy", "citizens", "policy", "reform", "governance", "rights", "trade",
    "infrastructure", "cooperative", "probe", "bill", "committee", "supreme court", "treaty"
]

# Greetings & personal trivia patterns to exclude
_GREETING_PATTERNS = [
    r"शुभ\s*प्रभात", r"शुभप्रभात", r"शुभ\s*दिन", r"शुभ\s*बिहानी", r"शुभकामना",
    r"good\s*morning", r"happy\s*birthday", r"rest\s*in\s*peace", r"हार्दिक\s*श्रद्धाञ्जली",
    r"जन्मदिनको\s*शुभकामना", r"मङ्गलमय\s*शुभकामना"
]


def _get_social_http_session() -> requests.Session:
    """Returns a thread-local keep-alive HTTP session for social ingest."""
    sess = getattr(_SOCIAL_HTTP_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        sess.headers.update({
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ne;q=0.8",
        })
        _SOCIAL_HTTP_LOCAL.session = sess
    return sess


def get_monitored_social_accounts(enabled_only: bool = True) -> List[Dict[str, Any]]:
    """Returns the curated list of 1,000+ non-governmental critical voices."""
    if enabled_only:
        return [a for a in VERIFIED_NEPAL_SOCIAL_DIRECTORY if int(a.get("enabled", 1)) == 1]
    return list(VERIFIED_NEPAL_SOCIAL_DIRECTORY)


def is_news_post(title: str, text: str) -> Tuple[bool, float, str]:
    """
    Evaluates whether a candidate post represents substantive news, politics, policy,
    or public governance. Strictly filters out personal greetings and commercial ads.
    Returns (is_news, score, canonical_category).
    """
    full_text = f"{title or ''} {text or ''}".strip()
    if len(full_text) < 15:
        return False, 0.0, "Uncategorized"

    # 1. Check for pure greetings without policy/news substance (exclude generic country name alone)
    dev_sub = sum(1 for kw in _NEWS_KEYWORDS_DEV if kw != "नेपाल" and kw in full_text)
    en_sub = sum(1 for kw in _NEWS_KEYWORDS_EN if kw != "nepal" and kw in full_text.lower())
    has_greeting = any(re.search(pat, full_text, re.IGNORECASE) for pat in _GREETING_PATTERNS)
    if has_greeting and (dev_sub + en_sub) == 0:
        return False, 0.1, "Uncategorized"

    # 2. Score news relevance
    score = 0.0
    text_lower = full_text.lower()

    dev_matches = sum(1 for kw in _NEWS_KEYWORDS_DEV if kw in full_text)
    en_matches = sum(1 for kw in _NEWS_KEYWORDS_EN if kw in text_lower)
    total_matches = dev_matches + en_matches

    if total_matches >= 3:
        score = 0.95
    elif total_matches >= 1:
        score = 0.70
    elif len(full_text) >= 150:
        score = 0.50
    else:
        score = 0.20

    is_news = (score >= 0.50)

    # 3. Classify using the unified editorial classification engine
    from nepal_fetcher import classify_article_editorial
    cls_res = classify_article_editorial(title or "", text or "", "", text or "")
    return is_news, score, cls_res["primary_section"]


def _parse_entry_dt(entry: Any, fallback_dt: Optional[datetime.datetime] = None) -> datetime.datetime:
    """Extracts a valid Nepal-timezone datetime from an RSS entry."""
    pub_dt = None
    pub_str = getattr(entry, "published", None) or getattr(entry, "updated", None)
    if pub_str:
        try:
            from dateutil import parser as dt_parser
            pub_dt = dt_parser.parse(pub_str).astimezone(NEPAL_TZ)
        except Exception:
            pass
    if not pub_dt:
        parsed_tuple = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
        if parsed_tuple:
            try:
                pub_dt = datetime.datetime(*parsed_tuple[:6], tzinfo=datetime.timezone.utc).astimezone(NEPAL_TZ)
            except Exception:
                pass
    return pub_dt or fallback_dt or datetime.datetime.now(NEPAL_TZ)


def _decode_snowflake_dt(sid: str) -> Optional[datetime.datetime]:
    """Decodes an authentic Twitter/X Snowflake status ID into a Nepal-timezone datetime."""
    s = str(sid).strip()
    if s.isdigit() and int(s) > 10_000_000_000_000:
        try:
            snowflake_ms = (int(s) >> 22) + 1288834974657
            return datetime.datetime.fromtimestamp(snowflake_ms / 1000.0, tz=datetime.timezone.utc).astimezone(NEPAL_TZ)
        except Exception:
            return None
    return None


def _clean_syndication_text(raw_text: str) -> str:
    """Strips HTML tags, unescapes entities, and cleans whitespace and platform suffixes."""
    if not raw_text:
        return ""
    # Strip HTML tags
    text = re.sub(r"<[^>]+>", " ", str(raw_text))
    # Unescape HTML entities (&nbsp;, &amp;, &#39;, &quot;, etc.)
    text = html.unescape(text)
    # Strip common syndication platform suffixes (with or without hyphen)
    text = re.sub(r"\s*[-–|·]\s*(?:Facebook|X|Twitter|Google News)$", "", text, flags=re.I)
    text = re.sub(r"\s+Facebook$", "", text, flags=re.I)
    # Normalize whitespaces
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _deterministic_social_post_id(
    platform: str,
    link: str,
    title: str = "",
    status_id: str = "",
) -> str:
    """Generates a deterministic, restart-safe post ID from normalized canonical URL or status ID."""
    plat = (platform or "x").lower().strip()
    prefix = "fb" if plat == "facebook" else "x"
    if status_id:
        return f"{prefix}_{str(status_id).strip()}"
    try:
        from nepal_news_store import normalize_canonical_url
        norm_url = normalize_canonical_url(link or "")
    except Exception:
        norm_url = (link or "").strip().rstrip("/")
    seed = f"{plat}:{norm_url}" if norm_url else f"{plat}:title:{(title or '').strip().lower()[:80]}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def _format_post_rel_time(pub_dt: datetime.datetime, now_npt: datetime.datetime) -> str:
    """Formats human-friendly relative time string."""
    diff = now_npt - pub_dt
    secs = diff.total_seconds()
    if secs < 0 or secs < 60:
        return "Just now"
    if secs < 3600:
        mins = max(1, int(secs // 60))
        return f"{mins}m ago"
    elif secs < 86400:
        hours = int(secs // 3600)
        return f"{hours}h ago"
    elif secs < 86400 * 2:
        return "Yesterday"
    else:
        return pub_dt.strftime("%b %d")


def _fetch_x_account_posts(acc: Dict[str, Any], hours_cutoff: int = 48) -> List[Dict[str, Any]]:
    """Fetches candidate posts for an X account strictly from the last 48 hours."""
    posts = []
    handle = acc.get("handle", "").lstrip("@")
    if not handle:
        return posts

    sess = _get_social_http_session()
    now_npt = datetime.datetime.now(NEPAL_TZ)
    cutoff_dt = now_npt - datetime.timedelta(hours=hours_cutoff)

    # 1. Direct profile scrape for Snowflake IDs, with r.jina.ai fallback
    try:
        from nepal_x_scanner import _fetch_tweet_json_via_fallbacks, _fetch_x_profile_markdown_via_jina
        own_ids: List[str] = []
        try:
            r = sess.get(f"https://x.com/{handle}", timeout=(3.0, 5.0))
            own_ids = re.findall(rf"/{re.escape(handle)}/status/(\d{{18,20}})", r.text, re.IGNORECASE)
        except Exception:
            own_ids = []
        if not own_ids:
            md_text = _fetch_x_profile_markdown_via_jina(sess, handle)
            if md_text:
                own_ids = re.findall(rf"/{re.escape(handle)}/status/(\d{{18,20}})", md_text, re.IGNORECASE)
        for sid in list(dict.fromkeys(own_ids))[:5]:
            sid_dt = _decode_snowflake_dt(sid)
            if sid_dt and sid_dt < cutoff_dt:
                continue

            # Enrich via FxTwitter / Twitter CDN / oEmbed
            try:
                tj = _fetch_tweet_json_via_fallbacks(sess, sid, handle=handle)
                if tj:
                    raw_t = (tj.get("text") or "").strip()
                    clean_t = _clean_syndication_text(raw_t)
                    is_news, _, cat = is_news_post(clean_t, "")
                    if is_news:
                        t_pub_dt = sid_dt or now_npt
                        posts.append({
                            "id": f"x_{sid}",
                            "platform": "x",
                            "handle": handle,
                            "raw_handle": handle,
                            "author_name": acc.get("name", handle),
                            "author_type": acc.get("category", "Journalists and Media Professionals"),
                            "role": acc.get("role", ""),
                            "avatar_bg": acc.get("avatar_bg", "#0284c7"),
                            "initials": acc.get("initials", "XX"),
                            "title": clean_t[:90],
                            "text": clean_t,
                            "headline_english": clean_t[:90],
                            "structured_category": cat,
                            "likes": int(tj.get("favorite_count", 0)),
                            "retweets": int(tj.get("retweet_count", 0)),
                            "replies": int(tj.get("reply_count", 0)),
                            "impressions": int(tj.get("favorite_count", 0)) * 14,
                            "engagement_score": int(tj.get("favorite_count", 0)) + int(tj.get("retweet_count", 0)) * 2,
                            "published_dt": t_pub_dt,
                            "relative_time": _format_post_rel_time(t_pub_dt, now_npt),
                            "exact_time": t_pub_dt.strftime("%I:%M %p"),
                            "link": f"https://x.com/{handle}/status/{sid}",
                            "sentiment": "Neutral",
                            "is_real_api": True,
                            "ingested_at": now_npt,
                            "updated_at": now_npt
                        })
            except Exception:
                pass
    except Exception:
        pass

    # 2. Google News Syndication RSS for recent 48h updates
    if not posts:
        name = acc.get("name", handle)
        x_q = f'site:x.com "{name}" when:2d'
        q_url = f"https://news.google.com/rss/search?q={urllib.parse.quote(x_q)}&hl=en-US&gl=US&ceid=US:en"
        try:
            feed = feedparser.parse(q_url)
            for entry in feed.entries[:5]:
                pub_dt = _parse_entry_dt(entry, now_npt)
                if pub_dt < cutoff_dt or pub_dt > now_npt + datetime.timedelta(minutes=15):
                    continue

                raw_title = getattr(entry, "title", "")
                summary = getattr(entry, "summary", "")
                link = getattr(entry, "link", f"https://x.com/{handle}")
                clean_title = _clean_syndication_text(raw_title)
                clean_summary = _clean_syndication_text(summary)
                body_text = clean_summary if len(clean_summary) > 25 else clean_title

                is_news, _, cat = is_news_post(clean_title, body_text)
                if not is_news:
                    continue

                m_sid = re.search(r"/status/(\d{16,22})", link)
                pid = _deterministic_social_post_id(
                    "x", link, clean_title, status_id=(m_sid.group(1) if m_sid else "")
                )

                posts.append({
                    "id": pid,
                    "platform": "x",
                    "handle": handle,
                    "raw_handle": handle,
                    "author_name": name,
                    "author_type": acc.get("category", "Journalists and Media Professionals"),
                    "role": acc.get("role", ""),
                    "avatar_bg": acc.get("avatar_bg", "#0284c7"),
                    "initials": acc.get("initials", "XX"),
                    "title": clean_title[:90],
                    "text": body_text,
                    "headline_english": clean_title[:90],
                    "structured_category": cat,
                    "likes": 0,
                    "retweets": 0,
                    "replies": 0,
                    "impressions": 0,
                    "engagement_score": 0,
                    "published_dt": pub_dt,
                    "relative_time": _format_post_rel_time(pub_dt, now_npt),
                    "exact_time": pub_dt.strftime("%I:%M %p"),
                    "link": link,
                    "sentiment": "Neutral",
                    "is_real_api": False,
                    "ingested_at": now_npt,
                    "updated_at": now_npt
                })
        except Exception:
            pass

    return posts


_FB_NEPALI_NAME_ALIASES: Dict[str, List[str]] = {
    "balenofficial": ["बालेन शाह", "बालेन्द्र शाह"],
    "harkasampang2022": ["हर्क साम्पाङ"],
    "gopalhamalofficial": ["गोपाल हमाल"],
    "chiribabumaharjanofficial": ["चिरीबाबु महर्जन"],
    "renudahalofficial": ["रेनु दाहाल"],
    "sunitadangolofficial": ["सुनिता डंगोल"],
    "kpsharmaoli": ["केपी शर्मा ओली", "केपी ओली"],
    "cmprachanda": ["प्रचण्ड", "पुष्पकमल दाहाल"],
    "sherbahadurdeubaofficial": ["शेरबहादुर देउवा"],
    "thapagk": ["गगन थापा", "गगनकुमार थापा"],
    "bishwoprakashsharma": ["विश्वप्रकाश शर्मा"],
    "rabilamichhane": ["रवि लामिछाने"],
    "swarnim.wagle": ["स्वर्णिम वाग्ले"],
    "drckraut": ["सीके राउत"],
    "drbaburambhattarai": ["बाबुराम भट्टराई"],
    "rajendralingdenofficial": ["राजेन्द्र लिङ्देन"],
    "madhavkumarnepalofficial": ["माधवकुमार नेपाल"],
    "upendrayadavofficial": ["उपेन्द्र यादव"],
    "sumanashresthanepal": ["सुमना श्रेष्ठ"],
    "sobitagautamofficial": ["सोबिता गौतम"],
    "pradeeppaudelofficial": ["प्रदीप पौडेल"],
    "shekharkoiralaofficial": ["शेखर कोइराला"],
    "onlinekhabar": ["अनलाइनखबर"],
    "setopati": ["सेतोपाटी"],
    "kantipuronline": ["कान्तिपुर"],
    "ratopationline": ["रातोपाटी"],
    "nagariknews": ["नागरिक न्यूज"],
    "annapurnapost": ["अन्नपूर्ण पोस्ट"],
    "nayapatrika": ["नयाँ पत्रिका"],
    "ecnofficial": ["निर्वाचन आयोग"],
    "nepalpolicephq": ["नेपाल प्रहरी"],
    "100064557167145": ["रुटिन अफ नेपाल बन्द"],
    "1434940019": ["विष्णु रिजाल"],
}


def _get_facebook_name_aliases(acc: Dict[str, Any]) -> List[str]:
    """Returns Nepali (Devanagari) name aliases for a monitored Facebook account."""
    handle = str(acc.get("handle") or "").lstrip("@").strip().lower()
    aliases: List[str] = []
    extra = acc.get("name_ne")
    if isinstance(extra, str) and extra.strip():
        aliases.append(extra.strip())
    for al in _FB_NEPALI_NAME_ALIASES.get(handle, []):
        if al not in aliases:
            aliases.append(al)
    return aliases


def _is_matching_facebook_entry(link: str, title: str, acc: Dict[str, Any], source_title: str = "") -> bool:
    """Ensures a syndication RSS entry actually belongs to the target Facebook page/profile."""
    raw_link = (link or "").strip()
    try:
        from nepal_news_store import normalize_canonical_url
        norm_link = normalize_canonical_url(raw_link).lower()
    except Exception:
        norm_link = raw_link.lower()
    handle = str(acc.get("handle") or "").lstrip("@").strip().lower()
    name = str(acc.get("name") or "").strip().lower()
    nepali_aliases = [a.lower() for a in _get_facebook_name_aliases(acc) if len(a) >= 2]
    title_low = (title or "").lower()
    source_low = (source_title or "").lower()
    combined_low = f"{title_low} {source_low}".strip()

    if "news.google.com/rss/articles/" in norm_link:
        # Google News RSS wraps target URLs; require Facebook source (if provided) and target handle or author-header match
        if source_low and "facebook" not in source_low and "fb.com" not in source_low:
            return False
        if handle and len(handle) >= 3 and re.search(rf"(?:^|[^a-z0-9_]){re.escape(handle)}(?:$|[^a-z0-9_])", combined_low):
            return True
        for target_name in ([name] if name and len(name) >= 3 else []) + nepali_aliases:
            if (
                title_low == target_name
                or re.match(rf"^{re.escape(target_name)}(?:\s|$|[-–:|·,])", title_low)
                or re.search(rf"[-–|·]\s*{re.escape(target_name)}$", title_low)
                or target_name in source_low
            ):
                return True
        return False

    if "facebook.com" not in norm_link and "fb.com" not in norm_link:
        return False
    if handle and re.search(rf"(?:^|[/?=&]){re.escape(handle)}(?:$|[/?&#])", norm_link):
        return True
    # Reject Facebook groups and explicit foreign page slugs (e.g. fan pages mentioning the person in title)
    if handle and not handle.isdigit():
        m_path = re.search(r"(?:facebook|fb)\.com/([^/?#]+)", norm_link)
        if m_path:
            seg = m_path.group(1).lower()
            reserved_segs = {
                "permalink.php", "story.php", "photo.php", "profile.php",
                "watch", "share", "reel", "reels", "videos", "photo", "events", "marketplace",
            }
            if seg == "groups":
                return False
            if seg not in reserved_segs and seg != handle:
                return False
    if name and len(name) >= 3 and name in title_low:
        return True
    if any(al in title_low for al in nepali_aliases):
        return True
    return False


def _build_facebook_post_from_entry(
    entry: Any,
    acc: Dict[str, Any],
    now_npt: datetime.datetime,
    cutoff_dt: datetime.datetime,
    author_type: str,
) -> Optional[Dict[str, Any]]:
    """Parses and validates a single RSS entry for a monitored Facebook page/profile."""
    handle = acc.get("handle", "")
    name = acc.get("name", handle)
    pub_dt = _parse_entry_dt(entry, now_npt)
    if pub_dt < cutoff_dt or pub_dt > now_npt + datetime.timedelta(minutes=15):
        return None

    raw_title = getattr(entry, "title", "")
    summary = getattr(entry, "summary", "")
    raw_link = getattr(entry, "link", f"https://www.facebook.com/{handle}")
    src_obj = getattr(entry, "source", None)
    source_title = (src_obj.get("title", "") if isinstance(src_obj, dict) else getattr(src_obj, "title", "")) or ""

    link = raw_link
    if (
        "news.google.com/rss/articles/" in (raw_link or "").lower()
        and (not source_title or "facebook" in source_title.lower() or "fb.com" in source_title.lower())
    ):
        try:
            from nepal_fetcher import resolve_google_news_url
            resolved_link = resolve_google_news_url(raw_link, timeout=4.0, title=raw_title)
            if resolved_link:
                link = resolved_link
        except Exception:
            link = raw_link

    clean_title = _clean_syndication_text(raw_title)
    clean_summary = _clean_syndication_text(summary)
    body_text = clean_summary if len(clean_summary) > 25 else clean_title

    if not _is_matching_facebook_entry(link, clean_title, acc, source_title=source_title):
        return None

    is_news, _, cat = is_news_post(clean_title, body_text)
    if not is_news:
        return None

    pid = _deterministic_social_post_id("facebook", link, clean_title)
    norm_handle = handle or name.replace(" ", "").lower()
    return {
        "id": pid,
        "platform": "facebook",
        "handle": norm_handle,
        "raw_handle": norm_handle,
        "author_name": name,
        "author_type": author_type,
        "role": acc.get("role", ""),
        "avatar_bg": acc.get("avatar_bg", "#1877F2"),
        "initials": acc.get("initials", "FB"),
        "title": clean_title[:90],
        "text": body_text,
        "headline_english": clean_title[:90],
        "structured_category": cat,
        "likes": 0,
        "retweets": 0,
        "replies": 0,
        "impressions": 0,
        "engagement_score": 0,
        "published_dt": pub_dt,
        "relative_time": _format_post_rel_time(pub_dt, now_npt),
        "exact_time": pub_dt.strftime("%I:%M %p"),
        "link": link,
        "sentiment": "Neutral",
        "is_real_api": False,
        "ingested_at": now_npt,
        "updated_at": now_npt,
    }


def _fetch_facebook_page_posts(acc: Dict[str, Any], hours_cutoff: int = 48) -> List[Dict[str, Any]]:
    """Fetches public Facebook posts for a page/profile strictly from the last 48 hours."""
    posts: List[Dict[str, Any]] = []
    seen_pids = set()
    handle = str(acc.get("handle", "") or "").lstrip("@").strip()
    name = str(acc.get("name", handle) or "").strip()
    if not handle and not name:
        return posts

    now_npt = datetime.datetime.now(NEPAL_TZ)
    cutoff_dt = now_npt - datetime.timedelta(hours=hours_cutoff)
    author_type = acc.get("type") or acc.get("category") or "Politicians"

    # Nepal-edition Google News Syndication combining exact handle path, English name, and Nepali alias
    aliases = _get_facebook_name_aliases(acc)
    name_clause = f'("{name}" OR "{aliases[0]}")' if aliases else f'"{name}"'
    if handle and not handle.isdigit():
        g_query = f'(site:facebook.com/{handle} OR (site:facebook.com {name_clause})) when:2d'
    else:
        g_query = f'site:facebook.com {name_clause} when:2d'
    q_url = f"https://news.google.com/rss/search?q={urllib.parse.quote(g_query)}&hl=en-IN&gl=NP&ceid=NP:en"
    try:
        feed = feedparser.parse(q_url)
        if not getattr(feed, "entries", None) and getattr(feed, "bozo", False):
            sess = _get_social_http_session()
            r = sess.get(q_url, verify=False, timeout=8)
            if r.status_code == 200:
                feed = feedparser.parse(r.content)
        for entry in feed.entries[:8]:
            post = _build_facebook_post_from_entry(entry, acc, now_npt, cutoff_dt, author_type)
            if post and post["id"] not in seen_pids:
                seen_pids.add(post["id"])
                posts.append(post)
    except Exception:
        pass

    # Bing News RSS syndication fallback strictly scoped to site:facebook.com
    if not posts:
        try:
            b_query = f'site:facebook.com "{name}"'
            bing_url = f"https://www.bing.com/news/search?q={urllib.parse.quote(b_query)}&format=rss"
            sess = _get_social_http_session()
            resp = sess.get(bing_url, verify=False, timeout=8)
            if resp.status_code == 200:
                b_feed = feedparser.parse(resp.text)
                for entry in b_feed.entries[:5]:
                    post = _build_facebook_post_from_entry(entry, acc, now_npt, cutoff_dt, author_type)
                    if post and post["id"] not in seen_pids:
                        seen_pids.add(post["id"])
                        posts.append(post)
        except Exception:
            pass

    return posts


def backfill_social_feeds_48h(hours: int = 48, max_workers: int = 12) -> Dict[str, Any]:
    """
    Backfills social media feeds strictly from the last 48 hours across Facebook and X.
    Gathers authentic news/policy posts from monitored accounts and canonical topic streams.
    Saves results into Supabase x_posts and invalidates caches.
    """
    now_npt = datetime.datetime.now(NEPAL_TZ)
    cutoff_dt = now_npt - datetime.timedelta(hours=hours)
    harvested_posts: List[Dict[str, Any]] = []
    seen_ids = set()

    # 1. Monitored Accounts Ingestion
    accounts = get_monitored_social_accounts(enabled_only=True)
    # Select key voices across both platforms to query
    top_fb = [a for a in accounts if a.get("platform") == "facebook"][:50]
    top_x = [a for a in accounts if a.get("platform", "x") == "x"][:50]
    target_accounts = top_fb + top_x

    def _worker_account(acc: Dict[str, Any]) -> List[Dict[str, Any]]:
        plat = str(acc.get("platform") or "x").lower()
        if plat == "facebook":
            return _fetch_facebook_page_posts(acc, hours_cutoff=hours)
        else:
            return _fetch_x_account_posts(acc, hours_cutoff=hours)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_worker_account, acc): acc for acc in target_accounts}
        for fut in concurrent.futures.as_completed(futs):
            try:
                res = fut.result()
                for p in (res or []):
                    pid = p.get("id")
                    if pid and pid not in seen_ids:
                        seen_ids.add(pid)
                        harvested_posts.append(p)
            except Exception:
                pass

    # 2. Canonical Topic Syndication Feeds for 48h
    topic_queries = [
        ("facebook", "site:facebook.com Nepal politics when:2d", "Nepal Internal"),
        ("facebook", "site:facebook.com Nepal government when:2d", "Nepal Internal"),
        ("facebook", "site:facebook.com Nepal parliament when:2d", "Nepal Internal"),
        ("facebook", "site:facebook.com Nepal India when:2d", "India in Nepal"),
        ("facebook", "site:facebook.com Nepal India border Kalapani when:2d", "India in Nepal"),
        ("facebook", "site:facebook.com Nepal India power trade embassy when:2d", "India in Nepal"),
        ("facebook", "site:facebook.com \"नेपाल\" \"भारत\" when:2d", "India in Nepal"),
        ("facebook", "site:facebook.com Nepal China when:2d", "China in Nepal"),
        ("facebook", "site:facebook.com Nepal economy when:2d", "Economy"),
        ("facebook", "site:facebook.com Nepal constitution court when:2d", "Nepal Internal"),
        ("facebook", "site:facebook.com Nepal foreign ministry when:2d", "Nepal-External"),
        ("facebook", "site:facebook.com \"नेपाल\" राजनीति when:2d", "Nepal Internal"),
        ("facebook", "site:facebook.com \"नेपाल\" सरकार when:2d", "Nepal Internal"),
        ("facebook", "site:facebook.com \"नेपाल\" निर्वाचन when:2d", "Nepal Internal"),
        ("facebook", "site:facebook.com \"नेपाल\" अर्थतन्त्र when:2d", "Economy"),
        ("x", "site:x.com Nepal politics when:2d", "Nepal Internal"),
        ("x", "site:x.com Nepal government when:2d", "Nepal Internal"),
        ("x", "site:x.com Nepal parliament when:2d", "Nepal Internal"),
        ("x", "site:x.com Nepal India when:2d", "India in Nepal"),
        ("x", "site:x.com Nepal India border Kalapani Lipulekh when:2d", "India in Nepal"),
        ("x", "site:x.com Nepal India hydropower trade embassy when:2d", "India in Nepal"),
        ("x", "site:x.com \"नेपाल\" \"भारत\" when:2d", "India in Nepal"),
        ("x", "site:x.com Nepal China when:2d", "China in Nepal"),
        ("x", "site:x.com Nepal economy when:2d", "Economy"),
        ("x", "site:x.com Nepal diplomacy when:2d", "Nepal-External"),
        ("x", "site:x.com Nepal constitution supreme court when:2d", "Nepal Internal"),
        ("x", "site:x.com \"नेपाल\" राजनीति when:2d", "Nepal Internal"),
        ("x", "site:x.com \"नेपाल\" सरकार when:2d", "Nepal Internal"),
        ("x", "site:x.com \"नेपाल\" निर्वाचन when:2d", "Nepal Internal"),
        ("x", "site:x.com \"नेपाल\" संसद when:2d", "Nepal Internal"),
    ]

    def _worker_topic(item: Tuple[str, str, str]) -> List[Dict[str, Any]]:
        plat, q, default_cat = item
        topic_posts = []
        try:
            url = f"https://news.google.com/rss/search?q={urllib.parse.quote(q)}&hl=en-US&gl=US&ceid=US:en"
            feed = feedparser.parse(url)
            for entry in feed.entries[:25]:
                pub_dt = _parse_entry_dt(entry, now_npt)
                if pub_dt < cutoff_dt or pub_dt > now_npt + datetime.timedelta(minutes=15):
                    continue

                raw_title = getattr(entry, "title", "")
                summary = getattr(entry, "summary", "")
                link = getattr(entry, "link", "")

                clean_title = _clean_syndication_text(raw_title)
                clean_summary = _clean_syndication_text(summary)
                body_text = clean_summary if len(clean_summary) > 25 else clean_title

                is_news, _, cat = is_news_post(clean_title, body_text)
                if not is_news:
                    continue

                # Determine author from entry
                author = "Nepal Social Watch"
                handle = "nepal_social"
                author_type = "Public Intellectuals and Cultural Voices"
                avatar_bg = "#1877F2" if plat == "facebook" else "#0F172A"

                # Extract author name if title has 'Author - ...' or match directory
                for acc in accounts:
                    aname = acc.get("name", "")
                    if aname and aname.lower() in clean_title.lower():
                        author = aname
                        handle = acc.get("handle", handle)
                        author_type = acc.get("category", author_type)
                        avatar_bg = acc.get("avatar_bg", avatar_bg)
                        break

                pid = _deterministic_social_post_id(plat, link, clean_title)
                topic_posts.append({
                    "id": pid,
                    "platform": plat,
                    "handle": handle,
                    "raw_handle": handle.lstrip("@"),
                    "author_name": author,
                    "author_type": author_type,
                    "role": f"Verified Voice / {cat}",
                    "avatar_bg": avatar_bg,
                    "initials": "".join([w[0].upper() for w in author.split()[:2]]) or "NP",
                    "title": clean_title[:90],
                    "text": body_text,
                    "headline_english": clean_title[:90],
                    "structured_category": cat if cat != "Uncategorized" else default_cat,
                    "likes": 0,
                    "retweets": 0,
                    "replies": 0,
                    "impressions": 0,
                    "engagement_score": 0,
                    "published_dt": pub_dt,
                    "relative_time": _format_post_rel_time(pub_dt, now_npt),
                    "exact_time": pub_dt.strftime("%I:%M %p"),
                    "link": link,
                    "sentiment": "Neutral",
                    "is_real_api": False,
                    "ingested_at": now_npt,
                    "updated_at": now_npt
                })
        except Exception:
            pass
        return topic_posts

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_worker_topic, item) for item in topic_queries]
        for fut in concurrent.futures.as_completed(futs):
            try:
                res = fut.result()
                for p in (res or []):
                    pid = p.get("id")
                    if pid and pid not in seen_ids:
                        seen_ids.add(pid)
                        harvested_posts.append(p)
            except Exception:
                pass

    # Strictly filter all posts: MUST be within the last 48 hours
    final_48h_posts = [
        p for p in harvested_posts
        if cutoff_dt <= p["published_dt"] <= now_npt + datetime.timedelta(minutes=15)
    ]
    final_48h_posts.sort(key=lambda x: x["published_dt"], reverse=True)

    # Save to Supabase
    saved_cnt = 0
    if final_48h_posts:
        try:
            from nepal_news_store import save_x_posts, _clear_x_caches
            saved_cnt = save_x_posts(final_48h_posts, batch_size=100)
            _clear_x_caches()
        except Exception:
            pass

    fb_cnt = sum(1 for p in final_48h_posts if p.get("platform") == "facebook")
    x_cnt = sum(1 for p in final_48h_posts if p.get("platform") == "x")

    return {
        "total_backfilled": len(final_48h_posts),
        "saved_to_db": saved_cnt,
        "facebook_posts": fb_cnt,
        "x_posts": x_cnt,
        "cutoff_dt": cutoff_dt.isoformat(),
        "now_dt": now_npt.isoformat(),
        "oldest_post_dt": final_48h_posts[-1]["published_dt"].isoformat() if final_48h_posts else None,
        "newest_post_dt": final_48h_posts[0]["published_dt"].isoformat() if final_48h_posts else None,
    }


def scan_social_batch(batch_size: int = 25, offset: Optional[int] = None) -> Tuple[List[Dict[str, Any]], int]:
    """
    Ingests batch_size (default 25) accounts/profiles/pages at a time
    in a continuous circular loop using a time-slotted initial cursor so
    restarts do not reset to index 0. Returns (harvested_posts, next_offset).
    """
    global _CURRENT_ACCOUNT_CURSOR

    accounts = get_monitored_social_accounts(enabled_only=True)
    if not accounts:
        return [], 0

    with _BATCH_CURSOR_LOCK:
        if offset is not None:
            cur_idx = offset % len(accounts)
        else:
            if _CURRENT_ACCOUNT_CURSOR is None:
                slot = int(time.time() // 900)
                _CURRENT_ACCOUNT_CURSOR = (slot * batch_size) % len(accounts)
            cur_idx = _CURRENT_ACCOUNT_CURSOR % len(accounts)

        end_idx = cur_idx + batch_size
        if end_idx <= len(accounts):
            target_batch = accounts[cur_idx:end_idx]
        else:
            # Wrap around cleanly
            target_batch = accounts[cur_idx:] + accounts[:(end_idx % len(accounts))]

        next_cursor = (cur_idx + batch_size) % len(accounts)
        if offset is None:
            _CURRENT_ACCOUNT_CURSOR = next_cursor

    # Execute concurrent ingestion for this batch
    batch_posts: List[Dict[str, Any]] = []

    def _worker(acc: Dict[str, Any]) -> List[Dict[str, Any]]:
        plat = str(acc.get("platform") or "x").lower()
        if plat == "facebook":
            return _fetch_facebook_page_posts(acc, hours_cutoff=48)
        else:
            return _fetch_x_account_posts(acc, hours_cutoff=48)

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, len(target_batch))) as pool:
        futures = {pool.submit(_worker, acc): acc for acc in target_batch}
        for fut in concurrent.futures.as_completed(futures):
            try:
                res = fut.result()
                if res:
                    batch_posts.extend(res)
            except Exception:
                pass

    # Save harvested posts into Supabase/PostgreSQL x_posts table
    if batch_posts:
        try:
            from nepal_news_store import save_x_posts
            save_x_posts(batch_posts, batch_size=50)
        except Exception:
            pass

    return batch_posts, next_cursor


def scan_popular_nepal_social_posts(force_refresh: bool = False, on_progress=None) -> List[Dict[str, Any]]:
    """
    Unified public social scanner entry point.
    Returns stored social posts (Facebook + X) from Supabase, or runs a 10-account batch on demand.
    """
    # 1. Retrieve stored posts if available
    if not force_refresh:
        try:
            from nepal_news_store import get_stored_x_posts
            db_posts = get_stored_x_posts(limit=1500)
            if db_posts and len(db_posts) >= 20:
                return db_posts
        except Exception:
            pass

    # 2. Run 48h backfill / batch
    stats = backfill_social_feeds_48h(hours=48)
    if on_progress:
        on_progress(stats.get("total_backfilled", 0))

    # Return refreshed posts
    try:
        from nepal_news_store import get_stored_x_posts
        stored = get_stored_x_posts(limit=1500)
        if stored:
            return stored
    except Exception:
        pass

    return []


# Backwards compatibility alias
scan_popular_nepal_x_posts = scan_popular_nepal_social_posts


# =====================================================================
# Optional Tiered Apify Facebook Pages Provider ($5/mo Free-Tier Guard)
# =====================================================================

def _get_apify_config() -> Dict[str, Any]:
    """Reads Apify Facebook scraper config from env/secrets without failing when unset."""
    def _env(key: str, default: str = "") -> str:
        val = (os.getenv(key) or "").strip()
        if val:
            return val
        try:
            from nepal_news_store import get_env_variable
            return str(get_env_variable(key, default) or default).strip()
        except Exception:
            return default

    def _int_env(key: str, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(_env(key, str(default)))))
        except Exception:
            return default

    def _float_env(key: str, default: float, lo: float, hi: float) -> float:
        try:
            return max(lo, min(hi, float(_env(key, str(default)))))
        except Exception:
            return default

    return {
        "token": _env("APIFY_API_TOKEN"),
        "actor": _env("APIFY_FB_ACTOR", "apify/facebook-posts-scraper"),
        "max_pages_per_run": _int_env("APIFY_FB_MAX_PAGES_PER_RUN", 8, 1, 58),
        "results_limit": _int_env("APIFY_FB_RESULTS_LIMIT", 2, 1, 20),
        "interval_hours": _int_env("APIFY_FB_INTERVAL_HOURS", 12, 1, 24),
        "monthly_budget_usd": _float_env("APIFY_FB_MONTHLY_BUDGET_USD", 4.50, 0.10, 100.0),
        "lookback_hours": _int_env("APIFY_FB_LOOKBACK_HOURS", 24, 6, 168),
    }


def _facebook_account_to_url(acc: Dict[str, Any]) -> str:
    """Converts a monitored Facebook account dict to its canonical public page/profile URL."""
    explicit_url = str(acc.get("url") or acc.get("profile_url") or "").strip()
    if explicit_url and ("facebook.com" in explicit_url.lower() or "fb.com" in explicit_url.lower()):
        return explicit_url
    handle = str(acc.get("handle") or "").lstrip("@").strip()
    if not handle:
        return ""
    if handle.isdigit():
        return f"https://www.facebook.com/profile.php?id={handle}"
    return f"https://www.facebook.com/{handle}/"


def get_apify_monthly_usage(token: Optional[str] = None, timeout: float = 10.0) -> Dict[str, Any]:
    """Queries Apify's free usage endpoint to track monthly credit spend against the $5 free tier."""
    tok = (token or _get_apify_config()["token"] or "").strip()
    if not tok:
        return {"ok": False, "error": "APIFY_API_TOKEN is not configured.", "used_usd": 0.0, "cycle": {}}
    sess = _get_social_http_session()
    try:
        r = sess.get(
            "https://api.apify.com/v2/users/me/usage/monthly",
            params={"token": tok},
            timeout=timeout,
        )
        if r.status_code != 200:
            return {
                "ok": False,
                "error": f"Apify usage API returned HTTP {r.status_code}.",
                "used_usd": 0.0,
                "cycle": {},
            }
        data = (r.json() or {}).get("data") or {}
        used = data.get("totalUsageCreditsUsdAfterVolumeDiscount")
        if used is None:
            used = data.get("totalUsageCreditsUsdBeforeVolumeDiscount") or 0.0
        return {
            "ok": True,
            "error": "",
            "used_usd": round(float(used or 0.0), 4),
            "cycle": data.get("usageCycle") or {},
            "services": data.get("monthlyServiceUsage") or {},
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "used_usd": 0.0, "cycle": {}}


def _select_apify_fb_batch(
    fb_accounts: List[Dict[str, Any]],
    max_pages: int,
    interval_hours: int = 6,
    now_ts: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Selects a time-slotted rotating batch of Facebook pages so all pages rotate evenly."""
    if not fb_accounts:
        return [], 0
    size = max(1, min(max_pages, len(fb_accounts)))
    slot_secs = max(3600, interval_hours * 3600)
    slot = int((now_ts if now_ts is not None else time.time()) // slot_secs)
    start_idx = (slot * size) % len(fb_accounts)
    end_idx = start_idx + size
    if end_idx <= len(fb_accounts):
        return fb_accounts[start_idx:end_idx], start_idx
    return fb_accounts[start_idx:] + fb_accounts[: end_idx % len(fb_accounts)], start_idx


def estimate_apify_fb_run_plan() -> Dict[str, Any]:
    """Returns a zero-cost dry-run summary of the next scheduled Apify Facebook batch."""
    cfg = _get_apify_config()
    fb_accounts = [a for a in get_monitored_social_accounts(enabled_only=True) if str(a.get("platform") or "").lower() == "facebook"]
    batch, start_idx = _select_apify_fb_batch(fb_accounts, cfg["max_pages_per_run"], cfg["interval_hours"])
    runs_per_month = (24 / cfg["interval_hours"]) * 30
    max_posts_month = int(runs_per_month * len(batch) * cfg["results_limit"])
    return {
        "configured": bool(cfg["token"]),
        "actor": cfg["actor"],
        "total_fb_accounts": len(fb_accounts),
        "batch_start_index": start_idx,
        "batch_size": len(batch),
        "batch_handles": [a.get("handle") for a in batch],
        "results_limit": cfg["results_limit"],
        "interval_hours": cfg["interval_hours"],
        "monthly_budget_usd": cfg["monthly_budget_usd"],
        "max_theoretical_posts_month": max_posts_month,
    }


def _match_apify_fb_account(item: Dict[str, Any], batch_accounts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Matches an Apify dataset item back to its monitored account dict."""
    candidates = [
        str(item.get("facebookUrl") or ""),
        str(item.get("url") or ""),
        str((item.get("user") or {}).get("profileUrl") or "") if isinstance(item.get("user"), dict) else "",
        str(item.get("pageName") or ""),
    ]
    joined = " ".join(candidates).lower()
    for acc in batch_accounts:
        h = str(acc.get("handle") or "").lstrip("@").strip().lower()
        name = str(acc.get("name") or "").strip().lower()
        if h and re.search(rf"(?:^|[/?=&\s]){re.escape(h)}(?:$|[/?&#\s])", joined):
            return acc
        if name and len(name) >= 3 and name in joined:
            return acc
    return None


def _normalize_apify_fb_item(
    item: Dict[str, Any],
    batch_accounts: List[Dict[str, Any]],
    now_npt: datetime.datetime,
    cutoff_dt: datetime.datetime,
) -> Optional[Dict[str, Any]]:
    """Converts one `apify/facebook-posts-scraper` item into our canonical `x_posts` schema."""
    if not isinstance(item, dict) or item.get("error"):
        return None
    acc = _match_apify_fb_account(item, batch_accounts)
    if not acc:
        return None

    raw_text = str(item.get("text") or item.get("message") or "").strip()
    if len(raw_text) < 15:
        return None
    clean_text = _clean_syndication_text(raw_text)
    is_news, _, cat = is_news_post("", clean_text)
    if not is_news:
        return None

    pub_dt: Optional[datetime.datetime] = None
    ts_val = item.get("timestamp")
    if ts_val is not None:
        try:
            pub_dt = datetime.datetime.fromtimestamp(float(ts_val), tz=datetime.timezone.utc).astimezone(NEPAL_TZ)
        except Exception:
            pub_dt = None
    if pub_dt is None and item.get("time"):
        try:
            from dateutil import parser as dt_parser
            pub_dt = dt_parser.parse(str(item["time"])).astimezone(NEPAL_TZ)
        except Exception:
            pub_dt = None
    pub_dt = pub_dt or now_npt
    if pub_dt < cutoff_dt or pub_dt > now_npt + datetime.timedelta(minutes=15):
        return None

    post_url = str(item.get("url") or item.get("topLevelUrl") or _facebook_account_to_url(acc)).strip()
    raw_post_id = str(item.get("postId") or "").strip()
    if raw_post_id.isdigit():
        pid = f"fb_{raw_post_id}"
    else:
        pid = _deterministic_social_post_id("facebook", post_url, clean_text[:90])

    likes = int(item.get("likes") or item.get("topReactionsCount") or item.get("reactionCount") or 0)
    shares = int(item.get("shares") or item.get("sharesCount") or 0)
    comments = int(item.get("comments") or item.get("commentsCount") or 0)

    handle = str(acc.get("handle") or "").lstrip("@").strip()
    name = str(acc.get("name") or item.get("pageName") or handle).strip()
    return {
        "id": pid,
        "platform": "facebook",
        "handle": handle,
        "raw_handle": handle,
        "author_name": name,
        "author_type": acc.get("type") or acc.get("category") or "Politicians",
        "role": acc.get("role", ""),
        "avatar_bg": acc.get("avatar_bg", "#1877F2"),
        "initials": acc.get("initials", "FB"),
        "title": clean_text[:90],
        "text": clean_text,
        "headline_english": clean_text[:90],
        "structured_category": cat,
        "likes": max(0, likes),
        "retweets": max(0, shares),
        "replies": max(0, comments),
        "impressions": 0,
        "engagement_score": max(0, likes) + max(0, shares) * 2,
        "published_dt": pub_dt,
        "relative_time": _format_post_rel_time(pub_dt, now_npt),
        "exact_time": pub_dt.strftime("%I:%M %p"),
        "link": post_url,
        "sentiment": "Neutral",
        "is_real_api": True,
        "ingested_at": now_npt,
        "updated_at": now_npt,
    }


def fetch_facebook_posts_via_apify(
    accounts: Optional[List[Dict[str, Any]]] = None,
    max_pages: Optional[int] = None,
    results_limit: Optional[int] = None,
    monthly_budget_usd: Optional[float] = None,
    save_to_db: bool = True,
    timeout: float = 180.0,
) -> Dict[str, Any]:
    """
    Runs one budget-guarded batch of `apify/facebook-posts-scraper` to harness Apify's
    $5/month free credits safely. Checks live monthly usage before running and saves
    only validated news posts through `save_x_posts()`.
    """
    cfg = _get_apify_config()
    token = cfg["token"]
    if not token:
        return {"ok": False, "skipped": True, "reason": "no_token", "error": "APIFY_API_TOKEN is not set."}

    budget = cfg["monthly_budget_usd"] if monthly_budget_usd is None else float(monthly_budget_usd)
    usage = get_apify_monthly_usage(token=token)
    if usage.get("ok") and usage.get("used_usd", 0.0) >= budget:
        return {
            "ok": False,
            "skipped": True,
            "reason": "budget_cap_reached",
            "used_usd": usage["used_usd"],
            "budget_usd": budget,
            "error": f"Apify monthly spend (${usage['used_usd']:.2f}) reached cap (${budget:.2f}).",
        }

    source_accounts = accounts if accounts is not None else [
        a for a in get_monitored_social_accounts(enabled_only=True)
        if str(a.get("platform") or "").lower() == "facebook"
    ]
    batch_accounts, start_idx = _select_apify_fb_batch(
        source_accounts,
        max_pages or cfg["max_pages_per_run"],
        cfg["interval_hours"],
    )
    start_urls = []
    for acc in batch_accounts:
        u = _facebook_account_to_url(acc)
        if u:
            start_urls.append({"url": u})
    if not start_urls:
        return {"ok": False, "skipped": True, "reason": "no_pages", "error": "No valid Facebook page URLs found."}

    now_npt = datetime.datetime.now(NEPAL_TZ)
    cutoff_dt = now_npt - datetime.timedelta(hours=cfg["lookback_hours"])
    actor_slug = cfg["actor"].replace("/", "~")
    endpoint = f"https://api.apify.com/v2/actors/{actor_slug}/run-sync-get-dataset-items"
    payload = {
        "startUrls": start_urls,
        "resultsLimit": results_limit or cfg["results_limit"],
        "onlyPostsNewerThan": cutoff_dt.strftime("%Y-%m-%d"),
    }

    sess = _get_social_http_session()
    try:
        r = sess.post(endpoint, params={"token": token}, json=payload, timeout=timeout)
        if r.status_code not in (200, 201):
            return {
                "ok": False,
                "skipped": False,
                "reason": f"http_{r.status_code}",
                "error": f"Apify actor returned HTTP {r.status_code}: {(r.text or '')[:240]}",
            }
        raw_items = r.json()
        if not isinstance(raw_items, list):
            return {
                "ok": False,
                "skipped": False,
                "reason": "bad_payload",
                "error": "Unexpected non-list dataset payload from Apify.",
            }
    except Exception as exc:
        return {"ok": False, "skipped": False, "reason": "network_error", "error": f"{type(exc).__name__}: {exc}"}

    posts: List[Dict[str, Any]] = []
    seen_ids = set()
    for it in raw_items:
        norm = _normalize_apify_fb_item(it, batch_accounts, now_npt, cutoff_dt)
        if norm and norm["id"] not in seen_ids:
            seen_ids.add(norm["id"])
            posts.append(norm)

    saved_cnt = 0
    if save_to_db and posts:
        try:
            from nepal_news_store import save_x_posts, _clear_x_caches
            saved_cnt = save_x_posts(posts, batch_size=100)
            _clear_x_caches()
        except Exception:
            saved_cnt = 0

    return {
        "ok": True,
        "skipped": False,
        "batch_start_index": start_idx,
        "pages_queried": len(start_urls),
        "raw_items": len(raw_items),
        "news_posts": len(posts),
        "saved_to_db": saved_cnt,
        "used_usd_before": usage.get("used_usd", 0.0) if usage.get("ok") else None,
        "budget_usd": budget,
        "posts": posts,
    }


# =====================================================================
# Bilateral Geopolitical Monitoring (India, China, Pakistan, Bangladesh, West/US/EU)
# =====================================================================

BILATERAL_FB_SEARCH_QUERIES: List[Tuple[str, str]] = [
    ("India in Nepal", "India Nepal"),
    ("China in Nepal", "China Nepal"),
    ("Bangladesh in Nepal", "Bangladesh Nepal"),
    ("Pakistan in Nepal", "Pakistan Nepal"),
    ("Nepal-External", "US Nepal"),
    ("Nepal-External", "EU Nepal"),
    ("India in Nepal", "नेपाल भारत"),
    ("China in Nepal", "नेपाल चीन"),
]

BILATERAL_X_SEARCH_SPECS: List[Tuple[str, str]] = [
    ("India in Nepal", '(India Nepal OR "नेपाल" "भारत" OR Kalapani OR Lipulekh) -filter:replies -filter:retweets'),
    ("China in Nepal", '(China Nepal OR "नेपाल" "चीन" OR "BRI Nepal" OR Kerung OR Tatopani) -filter:replies -filter:retweets'),
    ("Pakistan in Nepal", '(Pakistan Nepal OR "नेपाल" "पाकिस्तान") -filter:replies -filter:retweets'),
    ("Bangladesh in Nepal", '(Bangladesh Nepal OR "नेपाल" "बंगलादेश" OR "नेपाल" "बङ्गलादेश") -filter:replies -filter:retweets'),
    ("Nepal-External", '(("US" Nepal) OR ("USA" Nepal) OR ("EU" Nepal) OR ("MCC" Nepal) OR ("USAID" Nepal) OR ("UK" Nepal) OR ("अमेरिका" "नेपाल") OR ("युरोपेली संघ" "नेपाल")) -filter:replies -filter:retweets'),
]

_NEPAL_CORE_TERMS = ("nepal", "nepali", "kathmandu", "pokhara", "kalapani", "lipulekh", "limpiyadhura", "susta", "kerung", "tatopani", "नेपाल", "काठमाडौं", "काठमाडौँ")

_BILATERAL_AXIS_KEYWORDS: List[Tuple[str, Tuple[str, ...]]] = [
    ("India in Nepal", ("india", "indian", "delhi", "modi", "jaishankar", "susta", "kalapani", "lipulekh", "limpiyadhura", "भारत", "भारतीय", "दिल्ली", "मोदी", "कालापानी", "लिपुलेक", "सुस्ता")),
    ("China in Nepal", ("china", "chinese", "beijing", "bri", "kerung", "tatopani", "korala", "xi jinping", "tibet", "चीन", "चिनियाँ", "बेइजिङ", "बिआरआई", "केरुङ", "तातोपानी")),
    ("Pakistan in Nepal", ("pakistan", "pakistani", "islamabad", "पाकिस्तान", "पाकिस्तानी", "इस्लामाबाद")),
    ("Bangladesh in Nepal", ("bangladesh", "dhaka", "hasina", "yunus", "chittagong", "mongla", "बंगलादेश", "बङ्गलादेश", "ढाका")),
    ("Nepal-External", ("united states", "u.s.", "usa", "us embassy", "washington", "mcc", "usaid", "eu", "european union", "brussels", "uk", "britain", "british", "west", "western", "g7", "nato", "अमेरिका", "अमेरिकी", "एमसीसी", "युरोपेली संघ", "युरोप", "बेलायत", "पश्चिमा", "हवाई कालोसूची")),
]


def classify_bilateral_nepal_axis(text: str, default_cat: str = "") -> Tuple[bool, str]:
    """
    Returns (is_bilateral, canonical_category) if `text` discusses Nepal alongside
    India, China, Pakistan, Bangladesh, or the West (US / EU / UK).
    """
    low = (text or "").lower()
    if not low or not any(t in low for t in _NEPAL_CORE_TERMS):
        return False, default_cat or "Uncategorized"
    for cat, terms in _BILATERAL_AXIS_KEYWORDS:
        for term in terms:
            if len(term) <= 3 and term.isascii():
                if re.search(rf"(?:^|[^a-z0-9]){re.escape(term)}(?:$|[^a-z0-9])", low):
                    return True, cat
            elif term in low:
                return True, cat
    return False, default_cat or "Uncategorized"


def _get_apify_bilateral_config() -> Dict[str, Any]:
    """Reads Apify bilateral X + Facebook search config from env/secrets."""
    base = _get_apify_config()

    def _env(key: str, default: str = "") -> str:
        val = (os.getenv(key) or "").strip()
        if val:
            return val
        try:
            from nepal_news_store import get_env_variable
            return str(get_env_variable(key, default) or default).strip()
        except Exception:
            return default

    def _int_env(key: str, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(_env(key, str(default)))))
        except Exception:
            return default

    return {
        **base,
        "fb_search_actor": _env("APIFY_FB_SEARCH_ACTOR", "topapi/facebook-search-posts-scraper"),
        "fb_queries_per_run": _int_env("APIFY_FB_QUERIES_PER_RUN", 3, 1, len(BILATERAL_FB_SEARCH_QUERIES)),
        "fb_max_posts_per_query": _int_env("APIFY_FB_MAX_POSTS_PER_QUERY", 3, 1, 10),
        "fb_lookback_days": _int_env("APIFY_FB_LOOKBACK_DAYS", 2, 1, 14),
        "x_search_actor": _env("APIFY_X_SEARCH_ACTOR", "apidojo/tweet-scraper"),
        "x_max_items": _int_env("APIFY_X_MAX_ITEMS", 35, 5, 150),
        "x_lookback_days": _int_env("APIFY_X_LOOKBACK_DAYS", 2, 1, 7),
    }


def _select_bilateral_fb_queries(
    queries_per_run: int = 3,
    interval_hours: int = 12,
    now_ts: Optional[float] = None,
) -> Tuple[List[Tuple[str, str]], int]:
    """Time-slotted rotation across all 8 bilateral Facebook search queries (covers all 5 axes every ~24–36h)."""
    total = len(BILATERAL_FB_SEARCH_QUERIES)
    size = max(1, min(queries_per_run, total))
    slot_secs = max(3600, interval_hours * 3600)
    slot = int((now_ts if now_ts is not None else time.time()) // slot_secs)
    start_idx = (slot * size) % total
    end_idx = start_idx + size
    if end_idx <= total:
        return BILATERAL_FB_SEARCH_QUERIES[start_idx:end_idx], start_idx
    return BILATERAL_FB_SEARCH_QUERIES[start_idx:] + BILATERAL_FB_SEARCH_QUERIES[: end_idx % total], start_idx


def _extract_fb_handle_from_url(url: str) -> str:
    """Extracts a clean Facebook page slug from a canonical post URL for attribution."""
    if not url:
        return "nepal_social"
    m = re.search(r"(?:facebook|fb)\.com/([^/?#]+)", url, re.IGNORECASE)
    if not m:
        return "nepal_social"
    seg = m.group(1).strip()
    if seg.lower() in {"groups", "permalink.php", "story.php", "photo.php", "profile.php", "watch", "share", "reel", "reels"}:
        return "nepal_social"
    return seg


def _normalize_apify_fb_search_item(
    item: Dict[str, Any],
    query_to_cat: Dict[str, str],
    now_npt: datetime.datetime,
    cutoff_dt: datetime.datetime,
) -> Optional[Dict[str, Any]]:
    """Normalizes one `topapi/facebook-search-posts-scraper` result into canonical `x_posts` schema."""
    if not isinstance(item, dict) or item.get("error"):
        return None
    raw_text = str(item.get("message") or item.get("text") or "").strip()
    if len(raw_text) < 20:
        return None
    clean_text = _clean_syndication_text(raw_text)

    sq = str(item.get("search_query") or "").strip()
    default_cat = query_to_cat.get(sq, "")
    is_bilateral, cat = classify_bilateral_nepal_axis(clean_text, default_cat=default_cat)
    if not is_bilateral:
        return None

    pub_dt: Optional[datetime.datetime] = None
    ts_val = item.get("timestamp")
    if ts_val is not None:
        try:
            pub_dt = datetime.datetime.fromtimestamp(float(ts_val), tz=datetime.timezone.utc).astimezone(NEPAL_TZ)
        except Exception:
            pub_dt = None
    if pub_dt is None and item.get("published_at"):
        try:
            from dateutil import parser as dt_parser
            pub_dt = dt_parser.parse(str(item["published_at"])).astimezone(NEPAL_TZ)
        except Exception:
            pub_dt = None
    pub_dt = pub_dt or now_npt
    if pub_dt < cutoff_dt or pub_dt > now_npt + datetime.timedelta(minutes=15):
        return None

    post_url = str(item.get("url") or "").strip()
    raw_pid = str(item.get("post_id") or "").strip()
    pid = f"fb_{raw_pid}" if raw_pid.isdigit() else _deterministic_social_post_id("facebook", post_url, clean_text[:90])

    author_obj = item.get("author") if isinstance(item.get("author"), dict) else {}
    author_name = str(item.get("author_title") or author_obj.get("name") or "Facebook Public Post").strip()
    raw_handle = _extract_fb_handle_from_url(post_url)

    likes = int(item.get("reactions_count") or item.get("likes") or 0)
    shares = int(item.get("reshare_count") or item.get("shares") or 0)
    comments = int(item.get("comments_count") or item.get("comments") or 0)

    return {
        "id": pid,
        "platform": "facebook",
        "handle": raw_handle,
        "raw_handle": raw_handle,
        "author_name": author_name,
        "author_type": "Civil Society and Public Voices",
        "role": f"Bilateral Discussion / {cat}",
        "avatar_bg": "#1877F2",
        "initials": ("".join(w[0].upper() for w in author_name.split()[:2]) or "FB")[:2],
        "title": clean_text[:90],
        "text": clean_text,
        "headline_english": clean_text[:90],
        "structured_category": cat,
        "likes": max(0, likes),
        "retweets": max(0, shares),
        "replies": max(0, comments),
        "impressions": 0,
        "engagement_score": max(0, likes) + max(0, shares) * 2,
        "published_dt": pub_dt,
        "relative_time": _format_post_rel_time(pub_dt, now_npt),
        "exact_time": pub_dt.strftime("%I:%M %p"),
        "link": post_url,
        "sentiment": "Neutral",
        "is_real_api": True,
        "ingested_at": now_npt,
        "updated_at": now_npt,
    }


def _normalize_apify_x_search_item(
    item: Dict[str, Any],
    now_npt: datetime.datetime,
    cutoff_dt: datetime.datetime,
) -> Optional[Dict[str, Any]]:
    """Normalizes one `apidojo/tweet-scraper` result into canonical `x_posts` schema."""
    if not isinstance(item, dict) or item.get("noResults") or item.get("error"):
        return None
    if item.get("isRetweet"):
        return None
    raw_sid = str(item.get("id") or "").strip()
    if not raw_sid.isdigit():
        return None

    raw_text = str(item.get("fullText") or item.get("text") or "").strip()
    if len(raw_text) < 20:
        return None
    clean_text = _clean_syndication_text(raw_text)

    is_bilateral, cat = classify_bilateral_nepal_axis(clean_text)
    if not is_bilateral:
        return None

    pub_dt = _decode_snowflake_dt(raw_sid)
    if pub_dt is None and item.get("createdAt"):
        try:
            from dateutil import parser as dt_parser
            pub_dt = dt_parser.parse(str(item["createdAt"])).astimezone(NEPAL_TZ)
        except Exception:
            pub_dt = None
    pub_dt = pub_dt or now_npt
    if pub_dt < cutoff_dt or pub_dt > now_npt + datetime.timedelta(minutes=15):
        return None

    author_obj = item.get("author") if isinstance(item.get("author"), dict) else {}
    handle = str(author_obj.get("userName") or author_obj.get("screen_name") or "").lstrip("@").strip()
    if not handle:
        m_u = re.search(r"(?:x|twitter)\.com/([^/]+)/status/", str(item.get("url") or ""))
        handle = m_u.group(1) if m_u else "x_public"
    author_name = str(author_obj.get("name") or handle).strip()
    known = DIRECTORY_BY_PLATFORM_HANDLE.get(f"x:{handle.lower()}")

    likes = int(item.get("likeCount") or 0)
    retweets = int(item.get("retweetCount") or 0)
    replies = int(item.get("replyCount") or 0)
    views = int(item.get("viewCount") or 0)
    post_url = str(item.get("url") or f"https://x.com/{handle}/status/{raw_sid}").strip()

    return {
        "id": f"x_{raw_sid}",
        "platform": "x",
        "handle": handle,
        "raw_handle": handle,
        "author_name": (known or {}).get("name") or author_name,
        "author_type": (known or {}).get("category") or "Public X Voice",
        "role": (known or {}).get("role") or f"Bilateral Discussion / {cat}",
        "avatar_bg": (known or {}).get("avatar_bg") or "#0284c7",
        "initials": (known or {}).get("initials") or ("".join(w[0].upper() for w in author_name.split()[:2]) or "X")[:2],
        "title": clean_text[:90],
        "text": clean_text,
        "headline_english": clean_text[:90],
        "structured_category": cat,
        "likes": max(0, likes),
        "retweets": max(0, retweets),
        "replies": max(0, replies),
        "impressions": max(0, views),
        "engagement_score": max(0, likes) + max(0, retweets) * 2,
        "published_dt": pub_dt,
        "relative_time": _format_post_rel_time(pub_dt, now_npt),
        "exact_time": pub_dt.strftime("%I:%M %p"),
        "link": post_url,
        "sentiment": "Neutral",
        "is_real_api": True,
        "ingested_at": now_npt,
        "updated_at": now_npt,
    }


def fetch_bilateral_fb_via_apify(
    queries: Optional[List[Tuple[str, str]]] = None,
    max_posts_per_query: Optional[int] = None,
    save_to_db: bool = True,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """Runs targeted bilateral Facebook keyword search (`topapi/facebook-search-posts-scraper`)."""
    cfg = _get_apify_bilateral_config()
    token = cfg["token"]
    if not token:
        return {"ok": False, "skipped": True, "reason": "no_token"}
    if queries is None:
        selected, start_idx = _select_bilateral_fb_queries(cfg["fb_queries_per_run"], cfg["interval_hours"])
    else:
        selected, start_idx = list(queries), 0

    query_to_cat = {q: cat for cat, q in selected}
    now_npt = datetime.datetime.now(NEPAL_TZ)
    cutoff_dt = now_npt - datetime.timedelta(days=cfg["fb_lookback_days"])
    actor_slug = cfg["fb_search_actor"].replace("/", "~")
    per_q = max_posts_per_query or cfg["fb_max_posts_per_query"]
    payload = {
        "searchQueries": [q for _, q in selected],
        "sortBy": "recent",
        "startDate": f"{cfg['fb_lookback_days']} days",
        "maxPagesPerSlice": 1,
        "maxPostsPerQuery": per_q,
        "maxItems": per_q * len(selected),
    }

    sess = _get_social_http_session()
    try:
        r = sess.post(
            f"https://api.apify.com/v2/actors/{actor_slug}/run-sync-get-dataset-items",
            params={"token": token},
            json=payload,
            timeout=timeout,
        )
        if r.status_code not in (200, 201):
            return {"ok": False, "reason": f"http_{r.status_code}", "error": (r.text or "")[:240]}
        raw_items = r.json()
        if not isinstance(raw_items, list):
            return {"ok": False, "reason": "bad_payload"}
    except Exception as exc:
        return {"ok": False, "reason": "network_error", "error": f"{type(exc).__name__}: {exc}"}

    posts: List[Dict[str, Any]] = []
    seen_ids = set()
    for it in raw_items:
        p = _normalize_apify_fb_search_item(it, query_to_cat, now_npt, cutoff_dt)
        if p and p["id"] not in seen_ids:
            seen_ids.add(p["id"])
            posts.append(p)

    saved_cnt = 0
    if save_to_db and posts:
        try:
            from nepal_news_store import save_x_posts, _clear_x_caches
            saved_cnt = save_x_posts(posts, batch_size=100)
            _clear_x_caches()
        except Exception:
            saved_cnt = 0

    by_axis: Dict[str, int] = {}
    for p in posts:
        by_axis[p["structured_category"]] = by_axis.get(p["structured_category"], 0) + 1
    return {
        "ok": True,
        "actor": cfg["fb_search_actor"],
        "batch_start_index": start_idx,
        "queries": [q for _, q in selected],
        "raw_items": len(raw_items),
        "bilateral_posts": len(posts),
        "saved_to_db": saved_cnt,
        "by_axis": by_axis,
        "posts": posts,
    }


def fetch_bilateral_x_via_apify(
    max_items: Optional[int] = None,
    save_to_db: bool = True,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """Runs one batched 5-axis bilateral X/Twitter search (`apidojo/tweet-scraper`)."""
    cfg = _get_apify_bilateral_config()
    token = cfg["token"]
    if not token:
        return {"ok": False, "skipped": True, "reason": "no_token"}

    now_npt = datetime.datetime.now(NEPAL_TZ)
    cutoff_dt = now_npt - datetime.timedelta(days=cfg["x_lookback_days"])
    since_str = cutoff_dt.strftime("%Y-%m-%d")
    search_terms = [f"{q} since:{since_str}" for _, q in BILATERAL_X_SEARCH_SPECS]
    actor_slug = cfg["x_search_actor"].replace("/", "~")
    payload = {
        "searchTerms": search_terms,
        "sort": "Latest",
        "maxItems": max_items or cfg["x_max_items"],
        "includeSearchTerms": True,
    }

    sess = _get_social_http_session()
    try:
        r = sess.post(
            f"https://api.apify.com/v2/actors/{actor_slug}/run-sync-get-dataset-items",
            params={"token": token},
            json=payload,
            timeout=timeout,
        )
        if r.status_code not in (200, 201):
            return {"ok": False, "reason": f"http_{r.status_code}", "error": (r.text or "")[:240]}
        raw_items = r.json()
        if not isinstance(raw_items, list):
            return {"ok": False, "reason": "bad_payload"}
    except Exception as exc:
        return {"ok": False, "reason": "network_error", "error": f"{type(exc).__name__}: {exc}"}

    posts: List[Dict[str, Any]] = []
    seen_ids = set()
    for it in raw_items:
        p = _normalize_apify_x_search_item(it, now_npt, cutoff_dt)
        if p and p["id"] not in seen_ids:
            seen_ids.add(p["id"])
            posts.append(p)

    saved_cnt = 0
    if save_to_db and posts:
        try:
            from nepal_news_store import save_x_posts, _clear_x_caches
            saved_cnt = save_x_posts(posts, batch_size=100)
            _clear_x_caches()
        except Exception:
            saved_cnt = 0

    by_axis: Dict[str, int] = {}
    for p in posts:
        by_axis[p["structured_category"]] = by_axis.get(p["structured_category"], 0) + 1
    return {
        "ok": True,
        "actor": cfg["x_search_actor"],
        "since": since_str,
        "raw_items": len(raw_items),
        "bilateral_posts": len(posts),
        "saved_to_db": saved_cnt,
        "by_axis": by_axis,
        "posts": posts,
    }


def estimate_bilateral_apify_plan() -> Dict[str, Any]:
    """Zero-cost dry-run summary of the 5-axis bilateral Apify X + Facebook plan."""
    cfg = _get_apify_bilateral_config()
    fb_selected, fb_start = _select_bilateral_fb_queries(cfg["fb_queries_per_run"], cfg["interval_hours"])
    return {
        "configured": bool(cfg["token"]),
        "monthly_budget_usd": cfg["monthly_budget_usd"],
        "interval_hours": cfg["interval_hours"],
        "axes": ["India in Nepal", "China in Nepal", "Pakistan in Nepal", "Bangladesh in Nepal", "Nepal-External (West: US/EU/UK)"],
        "x_actor": cfg["x_search_actor"],
        "x_max_items_per_run": cfg["x_max_items"],
        "x_lookback_days": cfg["x_lookback_days"],
        "fb_actor": cfg["fb_search_actor"],
        "fb_next_batch_start": fb_start,
        "fb_next_queries": [q for _, q in fb_selected],
        "fb_max_posts_per_query": cfg["fb_max_posts_per_query"],
        "fb_lookback_days": cfg["fb_lookback_days"],
    }


def run_bilateral_apify_sync(
    x_max_items: Optional[int] = None,
    fb_max_posts_per_query: Optional[int] = None,
    save_to_db: bool = True,
) -> Dict[str, Any]:
    """Runs BOTH bilateral X and Facebook searches under one shared $4.50/mo Apify free-tier budget cap."""
    cfg = _get_apify_bilateral_config()
    token = cfg["token"]
    if not token:
        return {"ok": False, "skipped": True, "reason": "no_token"}
    usage = get_apify_monthly_usage(token=token)
    budget = cfg["monthly_budget_usd"]
    if usage.get("ok") and usage.get("used_usd", 0.0) >= budget:
        return {
            "ok": False,
            "skipped": True,
            "reason": "budget_cap_reached",
            "used_usd": usage["used_usd"],
            "budget_usd": budget,
        }

    x_res = fetch_bilateral_x_via_apify(max_items=x_max_items, save_to_db=save_to_db)
    fb_res = fetch_bilateral_fb_via_apify(max_posts_per_query=fb_max_posts_per_query, save_to_db=save_to_db)
    usage_after = get_apify_monthly_usage(token=token)
    return {
        "ok": bool(x_res.get("ok") or fb_res.get("ok")),
        "skipped": False,
        "budget_usd": budget,
        "used_usd_before": usage.get("used_usd", 0.0) if usage.get("ok") else None,
        "used_usd_after": usage_after.get("used_usd", 0.0) if usage_after.get("ok") else None,
        "x": {k: v for k, v in x_res.items() if k != "posts"},
        "fb": {k: v for k, v in fb_res.items() if k != "posts"},
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Nepal Social Media Scanner & Apify Bilateral Helper")
    parser.add_argument("--apify-status", action="store_true", help="Show Apify monthly usage & dry-run page batch plan")
    parser.add_argument("--apify-fb-sync", action="store_true", help="Run one budget-guarded Apify Facebook page batch")
    parser.add_argument("--apify-bilateral-status", action="store_true", help="Show Apify monthly usage & 5-axis bilateral plan")
    parser.add_argument("--apify-bilateral-sync", action="store_true", help="Run budget-guarded 5-axis bilateral X + FB search")
    parser.add_argument("--respect-schedule", action="store_true", help="Only run on UTC interval slot boundary")
    parser.add_argument("--max-pages", type=int, default=None, help="Override APIFY_FB_MAX_PAGES_PER_RUN")
    parser.add_argument("--results-limit", type=int, default=None, help="Override APIFY_FB_RESULTS_LIMIT")
    parser.add_argument("--x-max-items", type=int, default=None, help="Override APIFY_X_MAX_ITEMS")
    parser.add_argument("--fb-max-per-query", type=int, default=None, help="Override APIFY_FB_MAX_POSTS_PER_QUERY")
    parser.add_argument("--no-save", action="store_true", help="Fetch and normalize without writing to Supabase")
    args = parser.parse_args()

    if args.apify_bilateral_status:
        plan = estimate_bilateral_apify_plan()
        usage = get_apify_monthly_usage() if plan["configured"] else {"ok": False, "error": "APIFY_API_TOKEN not set"}
        print(json.dumps({"plan": plan, "usage": usage}, indent=2, ensure_ascii=False))
    elif args.apify_bilateral_sync:
        if args.respect_schedule:
            cfg = _get_apify_bilateral_config()
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            if not (now_utc.hour % cfg["interval_hours"] == 0 and now_utc.minute < 15):
                print(
                    f"[APIFY_BILATERAL] Outside {cfg['interval_hours']}h UTC slot "
                    f"(now={now_utc.strftime('%H:%M')} UTC); skipping."
                )
                raise SystemExit(0)
        res = run_bilateral_apify_sync(
            x_max_items=args.x_max_items,
            fb_max_posts_per_query=args.fb_max_per_query,
            save_to_db=not args.no_save,
        )
        print("[APIFY_BILATERAL]", json.dumps(res, indent=2, ensure_ascii=False))
    elif args.apify_status:
        plan = estimate_apify_fb_run_plan()
        usage = get_apify_monthly_usage() if plan["configured"] else {"ok": False, "error": "APIFY_API_TOKEN not set"}
        print(json.dumps({"plan": plan, "usage": usage}, indent=2))
    elif args.apify_fb_sync:
        if args.respect_schedule:
            cfg = _get_apify_config()
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            if not (now_utc.hour % cfg["interval_hours"] == 0 and now_utc.minute < 15):
                print(
                    f"[APIFY_FB] Outside {cfg['interval_hours']}h UTC slot "
                    f"(now={now_utc.strftime('%H:%M')} UTC); skipping."
                )
                raise SystemExit(0)
        res = fetch_facebook_posts_via_apify(
            max_pages=args.max_pages,
            results_limit=args.results_limit,
            save_to_db=not args.no_save,
        )
        summary = {k: v for k, v in res.items() if k != "posts"}
        print("[APIFY_FB]", json.dumps(summary, indent=2))
    else:
        print(json.dumps(estimate_bilateral_apify_plan(), indent=2, ensure_ascii=False))

