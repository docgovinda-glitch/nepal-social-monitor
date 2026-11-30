"""
executive_docx_exporter.py
Reference-Based Executive Word Document (.docx) Generation Engine
for the Nepal Media & Intelligence Monitor (Analytics & Export).

Master Reference Template:
    NEPAL DAILY NEWS DIGEST – 5th November 2026.docx
    (stored at templates/NEPAL_DAILY_NEWS_DIGEST_TEMPLATE.docx)

Reproduces the exact document format, structure, section sequence,
typography, colors, shading, numbering, margins, headers, footers,
red horizontal lines, and dynamic page numbering of the reference DOCX.
"""

import os
import io
import re
import html
import json
import datetime
import zoneinfo
import urllib.request
import urllib.parse
import concurrent.futures
from typing import List, Dict, Any, Optional, Tuple

import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE

NEPAL_TZ = zoneinfo.ZoneInfo("Asia/Kathmandu")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_PATHS = [
    os.path.join(BASE_DIR, "templates", "NEPAL_DAILY_NEWS_DIGEST_TEMPLATE.docx"),
    "/Users/pobpkf/Downloads/NEPAL DAILY NEWS DIGEST-5th November  2026.docx",
]

# Master section sequence for NEPAL DAILY NEWS DIGEST
# Note: Any section with 0 articles is automatically omitted.
REFERENCE_NEWS_SECTIONS = [
    "INDIA IN NEPAL",
    "CHINA IN NEPAL",
    "PAKISTAN IN NEPAL",
    "BANGLADESH IN NEPAL",
    "NEPAL-INTERNAL",
    "NEPAL-EXTERNAL",
    "ECONOMY",
]
TRENDING_SECTION_TITLE = "Today’s Top Trending News"

# Clean editorial source name mapping matching reference document conventions
SOURCE_NAME_MAP = {
    "OnlineKhabar (EN)": "Onlinekhabar",
    "OnlineKhabar (NP)": "Onlinekhabar",
    "OnlineKhabar": "Onlinekhabar",
    "NepalKhabar (EN)": "Nepalkhabar",
    "NepalKhabar": "Nepalkhabar",
    "Khabarhub (EN)": "Khabarhub",
    "Khabarhub (NP)": "Khabarhub",
    "Khabarhub": "Khabarhub",
    "Ratopati (EN)": "Ratopati",
    "Ratopati": "Ratopati",
    "Setopati (EN)": "Setopati",
    "Setopati": "Setopati",
    "Republica": "My Republica",
    "My Republica": "My Republica",
    "The Kathmandu Post": "The Kathmandu Post",
    "The Himalayan Times": "The Himalayan Times",
    "The Rising Nepal": "The Rising Nepal",
    "The Annapurna Express": "The Annapurna Express",
    "Annapurna Post": "Annapurna Post",
    "New Business Age": "New Business Age",
    "eKantipur": "eKantipur",
    "Gorkhapatra Online": "Gorkhapatra",
    "Nagarik News": "Nagarik News",
    "Naya Patrika": "Naya Patrika",
}

from nepal_summarizer import (
    _has_devanagari,
    _translate_ne_to_en,
    clean_journalistic_text,
    normalize_english_proper_nouns,
)


def format_editorial_source(raw_source: str, link: str = "") -> str:
    """Formats the portal/source name to match the reference document's (Source Name) style."""
    src = (raw_source or "").strip()
    if src in SOURCE_NAME_MAP:
        return SOURCE_NAME_MAP[src]
    # Strip (EN) / (NP) suffixes and @handles
    src = re.sub(r"\s*\((?:EN|NP)\)\s*$", "", src, flags=re.IGNORECASE).strip()
    if src in SOURCE_NAME_MAP:
        return SOURCE_NAME_MAP[src]
    if not src and link:
        low = link.lower()
        if "kathmandupost" in low:
            return "The Kathmandu Post"
        if "thehimalayantimes" in low:
            return "The Himalayan Times"
        if "myrepublica" in low:
            return "My Republica"
        if "onlinekhabar" in low:
            return "Onlinekhabar"
        if "khabarhub" in low:
            return "Khabarhub"
        if "nepalkhabar" in low:
            return "Nepalkhabar"
        if "ratopati" in low:
            return "Ratopati"
        if "setopati" in low:
            return "Setopati"
        if "risingnepal" in low:
            return "The Rising Nepal"
        if "theannapurnaexpress" in low:
            return "The Annapurna Express"
    return src or "Nepal Media"


def resolve_digest_category(article: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """
    Deterministic 3-tier resolver mapping an article into the unified 7 Digest Categories
    (returns `(canonical_category_or_None, provenance)`):
      Tier 1: Explicit manual override (`digest_section` / `digest_section_override`)
      Tier 2: Canonical normalized app classification (`primary_section` / `structured_category`)
              Note: `International News` and `Uncategorized` are excluded from Daily Digest -> (None, "non_digest")
      Tier 3: Weighted editorial classification fallback (`classify_article_editorial`) when unassigned/ambiguous
    """
    from nepal_config import (
        DIGEST_CATEGORIES,
        DIGEST_TO_DOCX_HEADING,
        NON_DIGEST_CATEGORIES,
        canonical_category,
    )

    _docx_to_app = {v.upper(): k for k, v in DIGEST_TO_DOCX_HEADING.items()}
    _docx_to_app["NEPAL-INTERNAL POLITICS"] = "Nepal Internal"

    # Tier 1: Explicit user override (either app name or uppercase DOCX heading)
    explicit_raw = str(article.get("digest_section_override") or article.get("digest_section") or "").strip()
    if explicit_raw:
        if explicit_raw.upper() in _docx_to_app:
            return _docx_to_app[explicit_raw.upper()], "manual"
        canon_exp = canonical_category(explicit_raw)
        if canon_exp in DIGEST_CATEGORIES:
            return canon_exp, "manual"
        if canon_exp in NON_DIGEST_CATEGORIES:
            return None, "manual_excluded"

    # Tier 2: Existing app classification (deterministic 1-to-1 bridge)
    raw_app = str(
        article.get("primary_section")
        or article.get("structured_category")
        or article.get("category")
        or ""
    ).strip()
    if raw_app:
        canon_app = canonical_category(raw_app)
        if canon_app in DIGEST_CATEGORIES:
            # Respect non-low-confidence app classification cleanly without keyword hijacking
            if not article.get("low_confidence"):
                return canon_app, "app_category"
        elif canon_app in NON_DIGEST_CATEGORIES:
            return None, "non_digest"

    # Tier 3: Weighted fallback via unified classify_article_editorial
    from nepal_fetcher import classify_article_editorial
    cls_res = classify_article_editorial(
        title=str(article.get("headline_english") or article.get("title") or article.get("text") or ""),
        summary=str(article.get("summary") or ""),
        source=str(article.get("source") or article.get("author_name") or article.get("stream") or ""),
        full_content=str(article.get("full_content") or ""),
    )
    fallback_cat = canonical_category(cls_res.get("primary_section"))
    if fallback_cat in DIGEST_CATEGORIES:
        return fallback_cat, "weighted_fallback"

    # If raw_app had a low-confidence digest tag, still honor it cleanly over dropping
    if raw_app and canonical_category(raw_app) in DIGEST_CATEGORIES:
        return canonical_category(raw_app), "app_category_low_conf"

    return None, "non_digest"


def classify_article_to_reference_section(article: Dict[str, Any]) -> str:
    """
    Maps an article to one of the 7 ordered uppercase DOCX section headings:
      INDIA IN NEPAL, CHINA IN NEPAL, PAKISTAN IN NEPAL, BANGLADESH IN NEPAL,
      NEPAL-INTERNAL, NEPAL-EXTERNAL, ECONOMY
    (Falls back to NEPAL-INTERNAL if an article is unmapped and passed explicitly to DOCX generation.)
    """
    from nepal_config import DIGEST_TO_DOCX_HEADING

    # Preserve legacy explicit DOCX header input if caller passed directly
    explicit_sec = str(article.get("digest_section") or "").strip().upper()
    if explicit_sec == "NEPAL-INTERNAL POLITICS":
        return "NEPAL-INTERNAL"
    if explicit_sec in REFERENCE_NEWS_SECTIONS:
        return explicit_sec

    canon_cat, _ = resolve_digest_category(article)
    if canon_cat and canon_cat in DIGEST_TO_DOCX_HEADING:
        return DIGEST_TO_DOCX_HEADING[canon_cat]
    return "NEPAL-INTERNAL"


def _title_tokens(title: str) -> set:
    stop = {
        "the", "and", "for", "with", "that", "this", "from", "into", "over",
        "after", "before", "under", "nepal", "nepali", "says", "said", "will",
        "govt", "government", "minister", "prime", "news", "today", "amid",
    }
    words = re.findall(r"[a-z0-9]{3,}", (title or "").lower())
    return {w for w in words if w not in stop}


def deduplicate_and_cluster_articles(articles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Preserves ALL news items published in the user's selected date and time range
    so no items are ever missed or collapsed. Only removes exact duplicate (link, title) records.
    """
    unique_items: List[Dict[str, Any]] = []
    seen_keys = set()

    for art in articles:
        link = (art.get("link") or "").strip()
        title = (art.get("title") or art.get("text") or "").strip()
        cid = art.get("canonical_id") or ""
        dedup_key = cid if cid else (link if link else title)
        if dedup_key and dedup_key in seen_keys:
            continue
        if dedup_key:
            seen_keys.add(dedup_key)

        item_copy = dict(art)
        item_copy["related_links"] = list(art.get("related_links") or [])
        unique_items.append(item_copy)

    return unique_items


# ==========================================
# LOW-LEVEL OPENXML (OXML) BUILDERS
# ==========================================

def _make_rPr(
    bold: bool = False,
    italic: bool = False,
    color: Optional[str] = None,
    shd_fill: Optional[str] = None,
    rStyle: Optional[str] = None,
    sz: int = 26,
) -> OxmlElement:
    """Creates a <w:rPr> element matching the reference document's exact Times New Roman 13pt formatting."""
    rPr = OxmlElement("w:rPr")
    if rStyle:
        rs = OxmlElement("w:rStyle")
        rs.set(qn("w:val"), rStyle)
        rPr.append(rs)

    rFonts = OxmlElement("w:rFonts")
    rFonts.set(qn("w:ascii"), "Times New Roman")
    rFonts.set(qn("w:hAnsi"), "Times New Roman")
    rFonts.set(qn("w:cs"), "Times New Roman")
    rPr.append(rFonts)

    if bold:
        rPr.append(OxmlElement("w:b"))
    if italic:
        rPr.append(OxmlElement("w:i"))
    if color:
        c = OxmlElement("w:color")
        c.set(qn("w:val"), color)
        rPr.append(c)

    sz_el = OxmlElement("w:sz")
    sz_el.set(qn("w:val"), str(sz))
    rPr.append(sz_el)

    szCs_el = OxmlElement("w:szCs")
    szCs_el.set(qn("w:val"), str(sz))
    rPr.append(szCs_el)

    if shd_fill:
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), shd_fill)
        rPr.append(shd)

    return rPr


def _make_section_heading_p(title_text: str, use_left_indent: bool = False) -> OxmlElement:
    """
    Builds a section heading <w:p> matching P0006/P0427/P0459/P1240/P1257/P1339:
    - Times New Roman, 13pt (sz=26), Bold, Red (FF0000), Shading (F0F2F3)
    - spacing before=44, line=276, lineRule=auto
    - ind firstLine=720 (or left=720 for Today's Top Trending News), jc=both
    """
    p = OxmlElement("w:p")
    pPr = OxmlElement("w:pPr")

    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:before"), "44")
    spacing.set(qn("w:line"), "276")
    spacing.set(qn("w:lineRule"), "auto")
    pPr.append(spacing)

    ind = OxmlElement("w:ind")
    if use_left_indent:
        ind.set(qn("w:left"), "720")
    else:
        ind.set(qn("w:firstLine"), "720")
    pPr.append(ind)

    jc = OxmlElement("w:jc")
    jc.set(qn("w:val"), "both")
    pPr.append(jc)

    pPr.append(_make_rPr(bold=True, color="FF0000", shd_fill="F0F2F3", sz=26))
    p.append(pPr)

    r = OxmlElement("w:r")
    r.append(_make_rPr(bold=True, color="FF0000", shd_fill="F0F2F3", sz=26))
    t = OxmlElement("w:t")
    if title_text.endswith(" ") or title_text.startswith(" "):
        t.set(qn("xml:space"), "preserve")
    t.text = title_text
    r.append(t)
    p.append(r)
    return p


def _make_empty_spacer_p(
    left_indent: Optional[int] = 720,
    justify: bool = True,
    bold: bool = False,
    italic: bool = False,
    red_shaded: bool = False,
) -> OxmlElement:
    """Builds an empty spacing paragraph matching the reference document's exact spacer paragraphs."""
    p = OxmlElement("w:p")
    pPr = OxmlElement("w:pPr")

    if red_shaded:
        spacing = OxmlElement("w:spacing")
        spacing.set(qn("w:before"), "44")
        spacing.set(qn("w:line"), "276")
        spacing.set(qn("w:lineRule"), "auto")
        pPr.append(spacing)

    if left_indent is not None:
        ind = OxmlElement("w:ind")
        ind.set(qn("w:left"), str(left_indent))
        pPr.append(ind)

    if justify:
        jc = OxmlElement("w:jc")
        jc.set(qn("w:val"), "both")
        pPr.append(jc)

    if red_shaded:
        pPr.append(_make_rPr(bold=True, color="FF0000", shd_fill="F0F2F3", sz=26))
    else:
        pPr.append(_make_rPr(bold=bold, italic=italic, sz=26))

    p.append(pPr)
    return p


def _make_headline_bullet_p(headline_text: str, num_id: int = 1) -> OxmlElement:
    """
    Builds a bulleted article headline <w:p> matching P0008 (numId=2) and P0031+ (numId=1):
    - Style: ListParagraph
    - numPr: ilvl=0, numId=1 (or 2 for the very first story)
    - Font: Times New Roman, 13pt (sz=26), Bold + Italic
    """
    p = OxmlElement("w:p")
    pPr = OxmlElement("w:pPr")

    pStyle = OxmlElement("w:pStyle")
    pStyle.set(qn("w:val"), "ListParagraph")
    pPr.append(pStyle)

    numPr = OxmlElement("w:numPr")
    ilvl = OxmlElement("w:ilvl")
    ilvl.set(qn("w:val"), "0")
    numId_el = OxmlElement("w:numId")
    numId_el.set(qn("w:val"), str(num_id))
    numPr.append(ilvl)
    numPr.append(numId_el)
    pPr.append(numPr)

    pPr.append(_make_rPr(bold=True, italic=True, sz=26))
    p.append(pPr)

    r = OxmlElement("w:r")
    r.append(_make_rPr(bold=True, italic=True, sz=26))
    t = OxmlElement("w:t")
    t.text = headline_text.strip()
    r.append(t)
    p.append(r)
    return p


def _make_source_p(source_name: str) -> OxmlElement:
    """
    Builds the (Source Name) attribution paragraph immediately below the headline:
    - Style: Normal, ind left=720
    - Font: Times New Roman, 13pt (sz=26), Regular
    """
    p = OxmlElement("w:p")
    pPr = OxmlElement("w:pPr")
    ind = OxmlElement("w:ind")
    ind.set(qn("w:left"), "720")
    pPr.append(ind)
    pPr.append(_make_rPr(bold=False, italic=False, sz=26))
    p.append(pPr)

    r = OxmlElement("w:r")
    r.append(_make_rPr(bold=False, italic=False, sz=26))
    t = OxmlElement("w:t")
    t.text = f"({source_name})"
    r.append(t)
    p.append(r)
    return p


def _make_body_p(text: str, bold: bool = False) -> OxmlElement:
    """
    Builds a body paragraph <w:p> matching P0011+:
    - Style: Normal, ind left=720, jc=both
    - Font: Times New Roman, 13pt (sz=26), Regular (or Bold for in-article subheadings)
    """
    p = OxmlElement("w:p")
    pPr = OxmlElement("w:pPr")

    ind = OxmlElement("w:ind")
    ind.set(qn("w:left"), "720")
    pPr.append(ind)

    jc = OxmlElement("w:jc")
    jc.set(qn("w:val"), "both")
    pPr.append(jc)

    pPr.append(_make_rPr(bold=bold, italic=False, sz=26))
    p.append(pPr)

    r = OxmlElement("w:r")
    r.append(_make_rPr(bold=bold, italic=False, sz=26))
    t = OxmlElement("w:t")
    t.text = text.strip()
    r.append(t)
    p.append(r)
    return p


def _make_hyperlink_p(doc_part, url: str) -> OxmlElement:
    """
    Builds a clickable URL hyperlink paragraph matching P0023:
    - Style: Normal, ind left=720, jc=both
    - Contains <w:hyperlink r:id="rId..." w:history="1"> with rStyle="Hyperlink", Times New Roman, 13pt (sz=26)
    """
    clean_url = (url or "").strip()
    p = OxmlElement("w:p")
    pPr = OxmlElement("w:pPr")

    ind = OxmlElement("w:ind")
    ind.set(qn("w:left"), "720")
    pPr.append(ind)

    jc = OxmlElement("w:jc")
    jc.set(qn("w:val"), "both")
    pPr.append(jc)

    pPr.append(_make_rPr(bold=False, italic=False, sz=26))
    p.append(pPr)

    if clean_url:
        r_id = doc_part.relate_to(clean_url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
        hyperlink = OxmlElement("w:hyperlink")
        hyperlink.set(qn("r:id"), r_id)
        hyperlink.set(qn("w:history"), "1")

        r = OxmlElement("w:r")
        r.append(_make_rPr(bold=False, italic=False, rStyle="Hyperlink", sz=26))
        t = OxmlElement("w:t")
        t.text = clean_url
        r.append(t)
        hyperlink.append(r)
        p.append(hyperlink)

    return p


def _make_trending_item_p(headline_text: str) -> OxmlElement:
    """
    Builds a numbered item in 'Today’s Top Trending News' matching P1341–P1350:
    - Style: ListParagraph
    - numPr: ilvl=0, numId=3 (decimal numbering 1., 2., 3., ...)
    - Font: Times New Roman, 13pt (sz=26), Regular
    """
    p = OxmlElement("w:p")
    pPr = OxmlElement("w:pPr")

    pStyle = OxmlElement("w:pStyle")
    pStyle.set(qn("w:val"), "ListParagraph")
    pPr.append(pStyle)

    numPr = OxmlElement("w:numPr")
    ilvl = OxmlElement("w:ilvl")
    ilvl.set(qn("w:val"), "0")
    numId_el = OxmlElement("w:numId")
    numId_el.set(qn("w:val"), "3")
    numPr.append(ilvl)
    numPr.append(numId_el)
    pPr.append(numPr)

    pPr.append(_make_rPr(bold=False, italic=False, sz=26))
    p.append(pPr)

    r = OxmlElement("w:r")
    r.append(_make_rPr(bold=False, italic=False, sz=26))
    t = OxmlElement("w:t")
    t.text = headline_text.strip()
    r.append(t)
    p.append(r)
    return p


_DOCX_STOP_MARKERS = (
    "लेखक के बारे में", "about the author", "i am sanjay", "deputy editor with",
    "during this period i have been covering", "very fond of art culture", "eager to learm",
    "हिन्दुस्तान भारत का एक प्रतिष्ठित", "hindustan is a prestigious hindi newspaper",
    "प्रतिक्रिया दिनुहोस्", "तपाईंको प्रतिक्रिया", "leave a reply", "post a comment",
    "भर्खरै पुराना लोकप्रिय", "साइनअप गर्नुहोस्", "खाता खोल्नु भएको छैन",
)

_DOCX_SKIP_SUBSTRINGS = (
    "ये भी पढ़ें", "ये भी पढ़ें", "यह भी पढ़ें", "यो पनि पढ्नुहोस्", "सम्बन्धित समाचार",
    "also read", "read also", "in photos:", "watch:", "अन्य..",
    "add as a preferred source on google", "join our whatsapp", "save & read from anywhere",
    "bookmark stories", "download live hindustan", "app डाउनलोड करें", "पढ़ने के लिए",
    "latest hindi news", "ताज़ा खबरें", "बॉलीवुड न्यूज",
    "cookie policy", "privacy policy", "all rights reserved", "subscribe to",
    "follow us on", "download our app", "click here to", "news summary generated",
    " - photo:", "photo:", "तस्बिर:", "तस्वीर:", "फाइल तस्बिर",
)

_DOCX_BYLINE_TIME_RE = re.compile(
    r"^(?:"
    r"by\s+[a-z\s]+\s*\|\s*(?:bureau|desk|team)"
    r"|published\s+by:"
    r"|world\s+desk,"
    r"|home\s*/"
    r"|last\s+updated\s*:"
    r"|\d+\s*min\s+read\b"
    r"|प्रकाशित\s*:"
    r"|अद्यावधिक\s*:"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2},\s+\d{4}\s*\|\s*updated"
    r"|hindi\s+news\s+"
    r"|delhi\s+latest\s+news\b"
    r")",
    re.IGNORECASE,
)


def _clean_article_paragraphs(raw_body: str, fallback_title: str, max_paragraphs: int = 40) -> List[str]:
    """Splits and filters article body text, stripping author bios, cross-links, promos, hashtags, and breadcrumbs."""
    txt = html.unescape(raw_body or "").strip()
    if not txt:
        return [fallback_title] if fallback_title else []

    raw_paras = re.split(r"\n\s*\n|\r\n\s*\r\n|\n", txt)
    cleaned = []
    seen = set()
    for p in raw_paras:
        p_clean = re.sub(r"\s+", " ", p).strip()
        if not p_clean:
            continue
        low = p_clean.lower()

        # Hard stop at author bios / comment blocks / newspaper boilerplate
        if any(m in low for m in _DOCX_STOP_MARKERS):
            break

        # Skip hashtags, FAQ accordions, cross-links, breadcrumbs, timestamps, captions, promos
        if p_clean.startswith("#") or p_clean.count("#") >= 2:
            continue
        if p_clean.startswith("✦") or p_clean.endswith(" −") or p_clean.endswith(" +"):
            continue
        if any(junk in low for junk in _DOCX_SKIP_SUBSTRINGS):
            continue
        if _DOCX_BYLINE_TIME_RE.search(p_clean) or " / world news / " in low:
            continue

        p_clean = clean_journalistic_text(p_clean)
        if not p_clean or len(p_clean) < 40 or len(p_clean.split()) < 7:
            continue
        if p_clean in seen:
            continue
        seen.add(p_clean)
        cleaned.append(p_clean)
        if len(cleaned) >= max_paragraphs:
            break

    if not cleaned and fallback_title:
        return [fallback_title]
    return cleaned


def _prepare_article_for_digest(art: Dict[str, Any], translate_missing: bool = True) -> Dict[str, Any]:
    """Ensures every exported article has a clean English headline and concise, clutter-free English paragraphs."""
    lang_raw = (art.get("language") or "").strip().lower()
    stream_raw = (art.get("stream") or "").strip().lower()
    lang_code = "hi" if (lang_raw == "hindi" or "indian" in stream_raw) else "ne"

    raw_title = html.unescape(art.get("headline_english") or art.get("title") or art.get("text") or "").strip()
    if translate_missing and (not raw_title or _has_devanagari(raw_title)):
        raw_title = _translate_ne_to_en(art.get("title") or art.get("text") or "", source_lang=lang_code)
    raw_title = re.sub(r"^[A-Za-z]+\s*:{2,}\s*", "", raw_title).strip()
    raw_title = normalize_english_proper_nouns(clean_journalistic_text(raw_title))

    raw_body = html.unescape(art.get("full_content") or art.get("summary") or art.get("text") or "").strip()
    pre_cleaned = _clean_article_paragraphs(raw_body, raw_title, max_paragraphs=40)

    if translate_missing and any(_has_devanagari(p) for p in pre_cleaned):
        joined_body = "\n\n".join(pre_cleaned)
        translated_body = _translate_ne_to_en(joined_body, source_lang=lang_code)
        paras = _clean_article_paragraphs(translated_body, raw_title, max_paragraphs=40)
    else:
        paras = pre_cleaned

    if translate_missing:
        paras = [normalize_english_proper_nouns(p) for p in paras if p and not _has_devanagari(p)]
        if not paras:
            fallback_sum = normalize_english_proper_nouns(
                _translate_ne_to_en((art.get("summary") or "").strip(), source_lang=lang_code)
            )
            if fallback_sum and not _has_devanagari(fallback_sum):
                paras = [fallback_sum]
            elif raw_title and not _has_devanagari(raw_title):
                paras = [raw_title]
    else:
        paras = [normalize_english_proper_nouns(p) for p in paras if p] or ([raw_title] if raw_title else [])

    link = (art.get("link") or "").strip()
    source_label = format_editorial_source(art.get("source") or art.get("author_name") or "", link)

    return {
        "headline": raw_title,
        "source": source_label,
        "paragraphs": paras,
        "link": link,
        "related_links": [u for u in (art.get("related_links") or []) if u and u != link][:4],
        "section": art.get("_target_section") or classify_article_to_reference_section(art),
    }


def generate_executive_word_digest(
    articles: List[Dict[str, Any]],
    output_path: Optional[str] = None,
    report_date: Optional[datetime.datetime] = None,
    enrich_missing_sections: bool = False,
    trending_headlines: Optional[List[str]] = None,
    fetch_missing_full_text: bool = True,
) -> bytes:
    """
    Generates an Executive Word Document (.docx) using the master reference template
    `NEPAL DAILY NEWS DIGEST – 5th November 2026.docx`.

    Preserves:
    - Cover title block (Section 0) with '   NEPAL DAILY NEWS DIGEST' (28pt Bold Times New Roman)
      and anchored red horizontal line (#D3081B)
    - Reporting Date subtitle (22pt Bold Times New Roman, centered)
    - Continuous section break into Section 1 and second red horizontal line (#D3081B)
    - Headers with 'NEPAL DAILY NEWS DIGEST' (#595959) and embedded border/background VML object
    - Footers with navy blue (#001E5E) dynamic PAGE number badge
    - Exact section sequence:
        1. INDIA IN NEPAL
        2. BANGLADESH IN NEPAL
        3. NEPAL-INTERNAL POLITICS 
        4. NEPAL-EXTERNAL
        5. ECONOMY
        6. Today’s Top Trending News
    """
    template_path = None
    for p in TEMPLATE_PATHS:
        if os.path.exists(p):
            template_path = p
            break
    if not template_path:
        raise FileNotFoundError(
            f"Master reference template not found. Checked: {TEMPLATE_PATHS}"
        )

    doc = docx.Document(template_path)

    # 1. Determine reporting date and update P002 in Section 0
    if report_date is None:
        # Use latest published_dt from articles if available, else current Nepal time
        dts = [
            a.get("published_dt")
            for a in articles
            if isinstance(a.get("published_dt"), datetime.datetime)
        ]
        report_date = max(dts) if dts else datetime.datetime.now(NEPAL_TZ)

    month_str = report_date.strftime("%B ")
    day_str = report_date.strftime("%d")
    year_str = report_date.strftime(", %Y")

    # P002 in the reference template holds the date in 3 runs: ['November ', '05', ', 2026']
    if len(doc.paragraphs) > 2:
        p_date = doc.paragraphs[2]
        if len(p_date.runs) >= 3:
            p_date.runs[0].text = month_str
            p_date.runs[1].text = day_str
            p_date.runs[2].text = year_str
            for extra_r in p_date.runs[3:]:
                extra_r.text = ""
        elif p_date.runs:
            p_date.runs[0].text = f"{month_str}{day_str}{year_str}"
            for extra_r in p_date.runs[1:]:
                extra_r.text = ""

    # 2. Remove old body paragraphs P006..end while preserving P000..P005 and final <w:sectPr>
    body_el = doc._body._body
    all_p = body_el.findall(qn("w:p"))
    for p_el in all_p[6:]:
        body_el.remove(p_el)

    # Remove any tables if present in body
    for tbl_el in body_el.findall(qn("w:tbl")):
        body_el.remove(tbl_el)

    # Prune old external hyperlink relationships from document.xml.rels so no stale links remain
    rels = doc.part.rels
    stale_rids = [
        rid
        for rid, rel in list(rels.items())
        if rel.is_external and rel.reltype == RELATIONSHIP_TYPE.HYPERLINK
    ]
    for rid in stale_rids:
        del rels[rid]

    # 3. Classify & cluster articles into the 5 exact reference sections
    grouped_raw: Dict[str, List[Dict[str, Any]]] = {sec: [] for sec in REFERENCE_NEWS_SECTIONS}
    for art in articles:
        sec = classify_article_to_reference_section(art)
        art_copy = dict(art)
        art_copy["_target_section"] = sec
        grouped_raw[sec].append(art_copy)

    # Optional enrichment from stored database if a reference section has 0 stories
    if enrich_missing_sections and any(len(grouped_raw[s]) == 0 for s in REFERENCE_NEWS_SECTIONS):
        try:
            from nepal_news_store import get_stored_articles, get_stored_indian_articles
            pool = get_stored_articles(limit=300) + get_stored_indian_articles(limit=100)
            # Prioritize English articles for backfill
            pool.sort(key=lambda x: (0 if _has_devanagari(x.get("title", "")) else 1), reverse=True)
            existing_links = {a.get("link") for a in articles if a.get("link")}
            for cand in pool:
                if cand.get("link") in existing_links:
                    continue
                sec = classify_article_to_reference_section(cand)
                if len(grouped_raw[sec]) == 0:
                    c_copy = dict(cand)
                    c_copy["_target_section"] = sec
                    grouped_raw[sec].append(c_copy)
                    existing_links.add(cand.get("link"))
        except Exception:
            pass

    grouped_clusters: Dict[str, List[Dict[str, Any]]] = {}
    for sec in REFERENCE_NEWS_SECTIONS:
        grouped_clusters[sec] = deduplicate_and_cluster_articles(grouped_raw[sec])

    # Fetch complete full text for ALL stories in the digest so every item covers the full text of the news
    if fetch_missing_full_text:
        all_stories_to_enrich = []
        for sec in REFERENCE_NEWS_SECTIONS:
            for st_item in grouped_clusters[sec]:
                if (st_item.get("link") or "").startswith("http"):
                    all_stories_to_enrich.append(st_item)

        if all_stories_to_enrich:
            try:
                from nepal_fetcher import batch_fetch_full_content
                batch_fetch_full_content(all_stories_to_enrich, max_workers=25)
            except Exception:
                pass

    # Prepare & translate (where needed) in parallel while preserving exact item order
    prepared_by_section: Dict[str, List[Dict[str, Any]]] = {sec: [] for sec in REFERENCE_NEWS_SECTIONS}
    flat_tasks: List[Tuple[str, Dict[str, Any]]] = []
    for sec in REFERENCE_NEWS_SECTIONS:
        for st_item in grouped_clusters[sec]:
            flat_tasks.append((sec, st_item))

    if flat_tasks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(_prepare_article_for_digest, item) for _, item in flat_tasks]
            for (sec, _), fut in zip(flat_tasks, futures):
                try:
                    prep = fut.result()
                    if prep.get("headline") and not _has_devanagari(prep["headline"]):
                        prepared_by_section[sec].append(prep)
                except Exception:
                    pass

    # 4. Append all generated paragraphs right before the final <w:sectPr>
    sectPr = body_el.find(qn("w:sectPr"))

    def _append_p(p_el: OxmlElement):
        if sectPr is not None:
            sectPr.addprevious(p_el)
        else:
            body_el.append(p_el)

    first_bullet_in_doc = True
    trending_candidates: List[str] = []

    for sec_idx, sec_title in enumerate(REFERENCE_NEWS_SECTIONS):
        sec_stories = prepared_by_section.get(sec_title, [])
        # Whenever there is no news in that section, simply remove/skip that section and move to the next section
        if not sec_stories:
            continue

        # Section Heading (Red FF0000 bold on F0F2F3 grey fill, firstLine=720)
        _append_p(_make_section_heading_p(sec_title, use_left_indent=False))
        # Empty spacer paragraph below section heading
        _append_p(_make_empty_spacer_p(left_indent=720, justify=True, bold=True, italic=True))

        for story in sec_stories:
            headline = story["headline"]
            source = story["source"]
            paragraphs = story["paragraphs"]
            link = story["link"]
            related_links = story["related_links"]

            if headline and headline not in trending_candidates:
                trending_candidates.append(headline)

            # 1) Bulleted Headline (numId=2 for very first story in doc, numId=1 for all subsequent)
            num_id = 2 if first_bullet_in_doc else 1
            first_bullet_in_doc = False
            _append_p(_make_headline_bullet_p(headline, num_id=num_id))

            # 2) (Source Name) immediately on next paragraph
            _append_p(_make_source_p(source))

            # 3) Empty spacer paragraph before body
            _append_p(_make_empty_spacer_p(left_indent=720, justify=False))

            # 4) Body paragraphs (13pt Regular, left=720, justified) separated by empty spacer paragraphs
            for para_text in paragraphs:
                _append_p(_make_body_p(para_text, bold=False))
                _append_p(_make_empty_spacer_p(left_indent=720, justify=True))

            # 5) Clickable Article URL Hyperlink
            if link:
                _append_p(_make_hyperlink_p(doc.part, link))
                _append_p(_make_empty_spacer_p(left_indent=720, justify=True))

            # 6) Optional 'More related news:' block matching P0025-P0029
            if related_links:
                _append_p(_make_body_p("More related news:", bold=False))
                for rel_url in related_links:
                    _append_p(_make_hyperlink_p(doc.part, rel_url))
                _append_p(_make_empty_spacer_p(left_indent=720, justify=True))

    # 5. Final Section: 'Today’s Top Trending News' (matching P1339-P1350)
    if trending_candidates or trending_headlines:
        _append_p(_make_section_heading_p(TRENDING_SECTION_TITLE, use_left_indent=True))
        _append_p(_make_empty_spacer_p(left_indent=720, justify=True, red_shaded=True))

        if trending_headlines:
            top_trending = [str(h).strip() for h in trending_headlines if str(h).strip()][:8]
        else:
            # Select representative top trending stories across active digest sections (6 items matching reference)
            top_trending = []
            section_quotas = [
                ("INDIA IN NEPAL", 2),
                ("CHINA IN NEPAL", 1),
                ("PAKISTAN IN NEPAL", 1),
                ("BANGLADESH IN NEPAL", 1),
                ("NEPAL-INTERNAL", 3),
                ("NEPAL-EXTERNAL", 1),
                ("ECONOMY", 1),
            ]
            for sec_name, quota in section_quotas:
                for st_item in prepared_by_section.get(sec_name, [])[:quota]:
                    hl = st_item.get("headline", "")
                    if hl and hl not in top_trending:
                        top_trending.append(hl)
            for hl in trending_candidates:
                if len(top_trending) >= 6:
                    break
                if hl not in top_trending:
                    top_trending.append(hl)
            top_trending = top_trending[:6]

        for tr_headline in top_trending:
            _append_p(_make_trending_item_p(tr_headline))

        # Trailing spacer paragraphs matching P1351-P1356
        _append_p(_make_empty_spacer_p(left_indent=720, justify=True, red_shaded=True))
        _append_p(_make_empty_spacer_p(left_indent=None, justify=False))

    bio = io.BytesIO()
    doc.save(bio)
    doc_bytes = bio.getvalue()

    if output_path:
        with open(output_path, "wb") as f:
            f.write(doc_bytes)

    return doc_bytes


def generate_digest_markdown_and_html(
    articles: List[Dict[str, Any]],
    report_date: Optional[datetime.datetime] = None,
    trending_headlines: Optional[List[str]] = None,
    translate_missing: bool = False,
) -> Tuple[str, str]:
    """
    Generates synchronized Markdown (.md) and printable HTML (.html) versions of the
    NEPAL DAILY NEWS DIGEST using the same section classification, clean text
    preparation, related links, and Today's Top Trending News structure.
    """
    if report_date is None:
        report_date = datetime.datetime.now(NEPAL_TZ)
    date_label = f"{report_date.strftime('%B')} {report_date.day}, {report_date.year}"

    by_sec: Dict[str, List[Dict[str, Any]]] = {s: [] for s in REFERENCE_NEWS_SECTIONS}
    auto_tr: List[str] = []
    for art in articles:
        sec = classify_article_to_reference_section(art)
        prep = _prepare_article_for_digest(art, translate_missing=translate_missing)
        by_sec.setdefault(sec, []).append(prep)
        hl = str(prep.get("headline") or "").strip()
        if hl and hl not in auto_tr:
            auto_tr.append(hl)

    tr_list = [str(h).strip() for h in (trending_headlines or auto_tr[:6]) if str(h).strip()][:6]

    md_lines = [f"# NEPAL DAILY NEWS DIGEST", f"**{date_label}**", ""]
    html_parts = [
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>",
        f"<title>NEPAL DAILY NEWS DIGEST — {html.escape(date_label)}</title>",
        "<style>body{font-family:'Times New Roman',Georgia,serif;max-width:860px;margin:32px auto;padding:0 24px;color:#111;line-height:1.55;}"
        "h1{text-align:center;font-size:26px;margin-bottom:4px;}h2.date{text-align:center;font-size:19px;margin-top:0;padding-bottom:10px;border-bottom:2px solid #D3081B;}"
        ".sec{background:#F0F2F3;color:#D3081B;font-weight:700;padding:5px 10px;margin:22px 0 12px;font-size:15px;}"
        ".hl{font-weight:700;font-style:italic;margin-bottom:2px;}.src{margin-left:18px;margin-bottom:8px;}"
        ".para{margin:8px 0 8px 18px;text-align:justify;}.url{margin:6px 0 6px 18px;word-break:break-all;}"
        "@media print{body{margin:12mm;}}</style></head><body>",
        "<h1>NEPAL DAILY NEWS DIGEST</h1>",
        f"<h2 class='date'>{html.escape(date_label)}</h2>",
    ]

    for sec in REFERENCE_NEWS_SECTIONS:
        stories = by_sec.get(sec) or []
        if not stories:
            continue
        md_lines.extend([f"## {sec}", ""])
        html_parts.append(f"<div class='sec'>{html.escape(sec)}</div>")
        for st_item in stories:
            hl = str(st_item.get("headline") or "").strip()
            src = str(st_item.get("source") or "").strip()
            lnk = str(st_item.get("link") or "").strip()
            rels = st_item.get("related_links") or []
            paras = st_item.get("paragraphs") or []

            md_lines.append(f"- ***{hl}***  ")
            if src:
                md_lines.append(f"  ({src})")
            md_lines.append("")
            html_parts.append(f"<div class='hl'>• {html.escape(hl)}</div>")
            if src:
                html_parts.append(f"<div class='src'>({html.escape(src)})</div>")

            for p in paras:
                md_lines.extend([p, ""])
                html_parts.append(f"<p class='para'>{html.escape(p)}</p>")

            if lnk:
                md_lines.extend([lnk, ""])
                esc_l = html.escape(lnk, quote=True)
                html_parts.append(f"<div class='url'><a href='{esc_l}'>{html.escape(lnk)}</a></div>")
            if rels:
                md_lines.append("More related news:")
                html_parts.append("<div class='para'>More related news:</div>")
                for ru in rels:
                    md_lines.append(f"- {ru}")
                    esc_r = html.escape(ru, quote=True)
                    html_parts.append(f"<div class='url'><a href='{esc_r}'>{html.escape(ru)}</a></div>")
                md_lines.append("")

    if tr_list:
        md_lines.extend([f"## {TRENDING_SECTION_TITLE}", ""])
        html_parts.append(f"<div class='sec'>{html.escape(TRENDING_SECTION_TITLE)}</div>")
        for h in tr_list:
            md_lines.append(f"- {h}")
            html_parts.append(f"<div class='src'>• {html.escape(h)}</div>")

    html_parts.append("</body></html>")
    return "\n".join(md_lines), "\n".join(html_parts)
