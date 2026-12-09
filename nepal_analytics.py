"""
nepal_analytics.py
Executive geopolitical analytics, bilingual media vs. social sentiment scoring,
and multi-format custom report exporters (.docx, .html, .md, .csv, .txt).
"""

from __future__ import annotations

import csv
import datetime
import html
import io
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

from nepal_config import canonical_category

GEOPOLITICAL_CATEGORIES: Tuple[str, ...] = (
    "India in Nepal",
    "China in Nepal",
    "Nepal-External",
    "Bangladesh in Nepal",
    "Pakistan in Nepal",
    "International News",
)

SENTIMENT_ORDER: Tuple[str, ...] = (
    "Alert / Critical",
    "Negative",
    "Neutral",
    "Positive",
)

_ALERT_KEYWORDS: Tuple[str, ...] = (
    "crisis", "clash", "clashes", "protest", "killed", "dead", "casualty", "arrest", "arrested",
    "blockade", "dispute", "encroachment", "emergency", "flood", "landslide", "earthquake",
    "riot", "strike", "bandh", "violation", "tension", "scandal", "probe", "raid",
    "झडप", "प्रदर्शन", "मृत्यु", "पक्राउ", "संकट", "विवाद", "आन्दोलन", "बाढी", "पहिरो",
    "भूकम्प", "नाकाबन्दी", "तनाव", "अतिक्रमण", "दुर्घटना", "तालाबन्दी",
)

_NEGATIVE_KEYWORDS: Tuple[str, ...] = (
    "corruption", "fraud", "scam", "deficit", "decline", "drop", "slump", "inflation",
    "delay", "stalled", "rift", "opposition", "criticize", "criticized", "concern",
    "warning", "shortage", "debt", "loss", "allegation", "boycott", "deadlock",
    "भ्रष्टाचार", "घाटा", "महँगी", "आलोचना", "अवरोध", "ढिलाइ", "असन्तुष्टि", "विरोध",
    "आरोप", "गिरावट", "समस्या", "अन्योल",
)

_POSITIVE_KEYWORDS: Tuple[str, ...] = (
    "agreement", "pact", "signed", "cooperation", "partnership", "growth", "surge",
    "inaugurated", "launched", "approved", "investment", "grant", "milestone", "peace",
    "breakthrough", "boost", "export", "record", "welcomed", "strengthen", "upgrade",
    "सम्झौता", "हस्ताक्षर", "सहकार्य", "उद्घाटन", "वृद्धि", "लगानी", "अनुदान", "सुधार",
    "स्वागत", "सफल", "निर्यात", "प्रगति", "साझेदारी",
)

_GEO_THEME_RULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (
        "Border & Sovereignty",
        (
            "border", "kalapani", "lipulekh", "limpiyadhura", "susta", "treaty", "1950",
            "boundary", "pillar", "territory", "सीमा", "कालापानी", "लिपुलेक", "सुस्ता", "सन्धि",
        ),
    ),
    (
        "Energy & Hydropower",
        (
            "hydropower", "electricity", "power trade", "transmission", "megawatt", "mw",
            "arun", "pancheshwar", "grid", "energy", "बिजुली", "जलविद्युत", "विद्युत", "ऊर्जा",
        ),
    ),
    (
        "Connectivity & BRI / Infra",
        (
            "bri", "belt and road", "railway", "kerung", "tatopani", "rasuwagadhi",
            "airport", "pokhara", "bhairahawa", "highway", "transit", "port",
            "बिआरआई", "रेल", "नाका", "विमानस्थल", "पारवहन",
        ),
    ),
    (
        "Trade, Aid & Finance",
        (
            "trade", "tariff", "customs", "import", "export", "loan", "grant", "mcc",
            "usaid", "world bank", "adb", "imf", "remittance", "investment",
            "व्यापार", "भन्सार", "ऋण", "अनुदान", "लगानी", "विप्रेषण",
        ),
    ),
    (
        "Diplomacy & Summits",
        (
            "embassy", "ambassador", "envoy", "foreign minister", "bilateral", "summit",
            "saarc", "bimstec", "united nations", "delegation", "visit", "jaishankar", "modi",
            "राजदूत", "दूतावास", "परराष्ट्र", "शिखर", "भ्रमण", "कूटनीति",
        ),
    ),
    (
        "Security & Defense",
        (
            "army", "military", "defense", "defence", "security", "gurkha", "agniveer",
            "armed", "intelligence", "policing", "सेना", "सुरक्षा", "रक्षा",
        ),
    ),
)


def score_media_item_tone(title: str, summary: str = "") -> str:
    """Deterministically classifies news tone into Alert / Critical, Negative, Positive, or Neutral."""
    blob = f"{title or ''} {summary or ''}".lower()
    if not blob.strip():
        return "Neutral"

    alert_hits = sum(1 for k in _ALERT_KEYWORDS if k in blob)
    neg_hits = sum(1 for k in _NEGATIVE_KEYWORDS if k in blob)
    pos_hits = sum(1 for k in _POSITIVE_KEYWORDS if k in blob)

    if alert_hits >= 2 or (alert_hits >= 1 and pos_hits == 0):
        return "Alert / Critical"
    if pos_hits > (neg_hits + alert_hits):
        return "Positive"
    if neg_hits > pos_hits:
        return "Negative"
    return "Neutral"


def normalize_sentiment_label(raw: Optional[str]) -> str:
    s = str(raw or "").strip().lower()
    if "alert" in s or "critical" in s or "crisis" in s:
        return "Alert / Critical"
    if "neg" in s or "friction" in s:
        return "Negative"
    if "pos" in s or "coop" in s:
        return "Positive"
    return "Neutral"


def compute_net_sentiment_index(counts: Dict[str, int]) -> int:
    """Computes a bounded [-100, +100] Net Sentiment Index from tone counts."""
    total = sum(int(v or 0) for v in counts.values())
    if total <= 0:
        return 0
    pos = int(counts.get("Positive", 0))
    neg = int(counts.get("Negative", 0))
    alert = int(counts.get("Alert / Critical", 0))
    raw_score = ((pos - (neg + 1.2 * alert)) / float(total)) * 100.0
    return int(max(-100, min(100, round(raw_score))))


def sentiment_index_descriptor(score: int) -> str:
    if score >= 20:
        return "Constructive / Cooperative"
    if score >= 5:
        return "Mildly Positive"
    if score <= -25:
        return "High Friction / Alert"
    if score <= -8:
        return "Cautious / Critical"
    return "Balanced / Neutral"


def detect_geopolitical_themes(text: str) -> List[str]:
    blob = (text or "").lower()
    matched: List[str] = []
    for theme_name, kws in _GEO_THEME_RULES:
        if any(k in blob for k in kws):
            matched.append(theme_name)
    return matched or ["General Diplomacy & Policy"]


def build_analytics_snapshot(ana_bundle: Dict[str, Any]) -> Dict[str, Any]:
    """
    Transforms `get_cached_analytics_bundle()` into a unified geopolitical, international,
    and media/social sentiment intelligence dataset.
    """
    nep_raw = ana_bundle.get("nepali") or []
    ind_raw = ana_bundle.get("indian") or []
    soc_raw = ana_bundle.get("x") or []

    records: List[Dict[str, Any]] = []

    for stream_name, src_list in (("Nepali Media", nep_raw), ("Indian Press", ind_raw)):
        for a in src_list:
            cat = canonical_category(a.get("primary_section") or a.get("structured_category"))
            title = str(a.get("title") or "").strip()
            hl_en = str(a.get("headline_english") or "").strip()
            summary = str(a.get("summary") or "").strip()
            disp_title = hl_en or title
            tone = score_media_item_tone(f"{title} {hl_en}", summary)
            pub_dt = a.get("published_dt")
            hr_bucket = pub_dt.replace(minute=0, second=0, microsecond=0) if isinstance(pub_dt, datetime.datetime) else None
            is_geo = cat in GEOPOLITICAL_CATEGORIES
            themes = detect_geopolitical_themes(f"{title} {hl_en} {summary}") if is_geo else []
            records.append({
                "stream": stream_name,
                "platform": "Press",
                "is_social": False,
                "source": str(a.get("source") or stream_name).strip(),
                "title": title,
                "headline_en": disp_title,
                "summary": summary,
                "category": cat,
                "is_geopolitical": is_geo,
                "themes": themes,
                "sentiment": tone,
                "tone": tone,
                "published_dt": pub_dt,
                "hour": hr_bucket,
                "timestamp": str(a.get("exact_time") or a.get("relative_time") or "").strip(),
                "link": str(a.get("link") or "").strip(),
            })

    for p in soc_raw:
        cat = canonical_category(p.get("structured_category"))
        txt = re.sub(r"\s+", " ", str(p.get("text") or "")).strip()
        plat_raw = str(p.get("platform") or "x").strip().lower()
        plat_lbl = "Facebook" if plat_raw == "facebook" else "X"
        raw_sent = p.get("sentiment")
        sent = normalize_sentiment_label(raw_sent) if raw_sent else score_media_item_tone(txt, "")
        pub_dt = p.get("published_dt")
        hr_bucket = pub_dt.replace(minute=0, second=0, microsecond=0) if isinstance(pub_dt, datetime.datetime) else None
        is_geo = cat in GEOPOLITICAL_CATEGORIES
        themes = detect_geopolitical_themes(txt) if is_geo else []
        author = str(p.get("author_name") or "").strip()
        handle = str(p.get("handle") or "").strip()
        src_disp = f"{author} (@{handle})" if (author and handle and plat_lbl == "X") else (author or handle or plat_lbl)
        records.append({
            "stream": "Social Media",
            "platform": plat_lbl,
            "is_social": True,
            "source": src_disp,
            "title": txt[:150],
            "headline_en": txt[:150],
            "summary": txt,
            "category": cat,
            "is_geopolitical": is_geo,
            "themes": themes,
            "sentiment": sent,
            "tone": sent,
            "published_dt": pub_dt,
            "hour": hr_bucket,
            "timestamp": str(p.get("exact_time") or p.get("relative_time") or "").strip(),
            "link": str(p.get("link") or "").strip(),
        })

    records.sort(
        key=lambda r: r["published_dt"] if isinstance(r.get("published_dt"), datetime.datetime) else datetime.datetime.min.replace(tzinfo=datetime.timezone.utc),
        reverse=True,
    )

    total_n = len(records)
    geo_records = [r for r in records if r["is_geopolitical"]]
    media_records = [r for r in records if not r["is_social"]]
    social_records = [r for r in records if r["is_social"]]

    cat_counts = Counter(r["category"] for r in records)
    india_n = cat_counts.get("India in Nepal", 0)
    china_n = cat_counts.get("China in Nepal", 0)
    ext_n = cat_counts.get("Nepal-External", 0)
    reg_n = cat_counts.get("Bangladesh in Nepal", 0) + cat_counts.get("Pakistan in Nepal", 0)
    intl_n = cat_counts.get("International News", 0)

    media_tone_counts = Counter(r["sentiment"] for r in media_records)
    social_tone_counts = Counter(r["sentiment"] for r in social_records)
    media_idx = compute_net_sentiment_index(media_tone_counts)
    social_idx = compute_net_sentiment_index(social_tone_counts)
    alert_total = media_tone_counts.get("Alert / Critical", 0) + social_tone_counts.get("Alert / Critical", 0)

    # Hourly sparklines (sorted oldest -> newest, up to 12 buckets)
    hours_sorted = sorted({r["hour"] for r in records if r["hour"] is not None})[-12:]
    spark_geo = [sum(1 for r in geo_records if r["hour"] == h) for h in hours_sorted]
    spark_india = [sum(1 for r in records if r["hour"] == h and r["category"] == "India in Nepal") for h in hours_sorted]
    spark_china = [sum(1 for r in records if r["hour"] == h and r["category"] == "China in Nepal") for h in hours_sorted]
    spark_ext = [sum(1 for r in records if r["hour"] == h and r["category"] in ("Nepal-External", "Bangladesh in Nepal", "Pakistan in Nepal", "International News")) for h in hours_sorted]

    theme_counts: Counter = Counter()
    for r in geo_records:
        for th in r["themes"]:
            theme_counts[th] += 1

    return {
        "records": records,
        "geo_records": geo_records,
        "media_records": media_records,
        "social_records": social_records,
        "total_count": total_n,
        "geo_count": len(geo_records),
        "geo_share_pct": round((len(geo_records) / total_n) * 100.0, 1) if total_n else 0.0,
        "india_count": india_n,
        "china_count": china_n,
        "external_count": ext_n,
        "regional_count": reg_n,
        "intl_count": intl_n,
        "category_counts": dict(cat_counts),
        "theme_counts": dict(theme_counts),
        "media_tone_counts": dict(media_tone_counts),
        "social_tone_counts": dict(social_tone_counts),
        "media_sentiment_index": media_idx,
        "social_sentiment_index": social_idx,
        "sentiment_divergence": social_idx - media_idx,
        "alert_count": alert_total,
        "sparklines": {
            "geo": spark_geo if len(spark_geo) >= 2 else None,
            "india": spark_india if len(spark_india) >= 2 else None,
            "china": spark_china if len(spark_china) >= 2 else None,
            "ext": spark_ext if len(spark_ext) >= 2 else None,
        },
    }


def format_metrics_summary_for_prompt(snap: Dict[str, Any], filtered_items: Sequence[Dict[str, Any]]) -> str:
    """Formats a compact quantitative summary string for grounding custom AI reports."""
    m_idx = snap.get("media_sentiment_index", 0)
    s_idx = snap.get("social_sentiment_index", 0)
    return (
        f"- Total Monitored Window: {snap.get('total_count', 0)} items (Filtered selection: {len(filtered_items)} items)\n"
        f"- Geopolitical & Foreign Affairs Volume: {snap.get('geo_count', 0)} items ({snap.get('geo_share_pct', 0)}% of window) — "
        f"India-Nepal: {snap.get('india_count', 0)}, China-Nepal: {snap.get('china_count', 0)}, "
        f"Nepal-External: {snap.get('external_count', 0)}, Regional (BD/PK): {snap.get('regional_count', 0)}, International: {snap.get('intl_count', 0)}\n"
        f"- Mainstream Media Tone Index: {m_idx:+d}/100 ({sentiment_index_descriptor(m_idx)})\n"
        f"- Social Media Sentiment Index: {s_idx:+d}/100 ({sentiment_index_descriptor(s_idx)}), Alert/Critical Signals: {snap.get('alert_count', 0)}"
    )


def _honest_report_engine_label(engine_label: str) -> str:
    raw = str(engine_label or "").strip()
    if not raw:
        return "Tier 3 · Deterministic Analytical Engine"
    try:
        from nepal_ai import format_honest_tier_badge
        return format_honest_tier_badge(raw)
    except Exception:
        return raw


def export_report_docx(
    report_title: str,
    report_markdown: str,
    timeframe_label: str,
    engine_label: str,
    snap: Dict[str, Any],
    items: Sequence[Dict[str, Any]],
) -> bytes:
    """Builds a formatted Word (.docx) executive briefing document."""
    from docx import Document
    from docx.shared import Pt, RGBColor

    doc = Document()
    title_h = doc.add_heading(report_title, level=0)
    for run in title_h.runs:
        run.font.color.rgb = RGBColor(15, 23, 42)

    eff_engine = _honest_report_engine_label(engine_label)
    meta_p = doc.add_paragraph()
    meta_run = meta_p.add_run(
        f"Timeframe: {timeframe_label}   |   Engine: {eff_engine}   |   Evidence Sample: {len(items)} items"
    )
    meta_run.font.size = Pt(9.5)
    meta_run.font.color.rgb = RGBColor(100, 116, 139)

    # Quantitative KPI summary table
    tbl = doc.add_table(rows=2, cols=4)
    tbl.style = "Table Grid"
    headers = ["Geopolitical Share", "India / China Tracks", "Media Tone Index", "Social Sentiment Index"]
    vals = [
        f"{snap.get('geo_count', 0)} ({snap.get('geo_share_pct', 0)}%)",
        f"IN: {snap.get('india_count', 0)} | CN: {snap.get('china_count', 0)}",
        f"{snap.get('media_sentiment_index', 0):+d} ({sentiment_index_descriptor(snap.get('media_sentiment_index', 0))})",
        f"{snap.get('social_sentiment_index', 0):+d} ({sentiment_index_descriptor(snap.get('social_sentiment_index', 0))})",
    ]
    for idx_c, h_txt in enumerate(headers):
        cell_h = tbl.rows[0].cells[idx_c]
        cell_h.text = h_txt
        for r in cell_h.paragraphs[0].runs:
            r.bold = True
            r.font.size = Pt(9)
        cell_v = tbl.rows[1].cells[idx_c]
        cell_v.text = vals[idx_c]
        for r in cell_v.paragraphs[0].runs:
            r.font.size = Pt(9.5)

    doc.add_paragraph("")

    # Parse markdown body into clean Word headings & bullets
    for raw_line in (report_markdown or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        clean_plain = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
        clean_plain = re.sub(r"`(.+?)`", r"\1", clean_plain)
        if line.startswith("#### "):
            doc.add_heading(clean_plain[5:].strip(), level=3)
        elif line.startswith("### "):
            doc.add_heading(clean_plain[4:].strip(), level=2)
        elif line.startswith("## ") or line.startswith("# "):
            lvl_txt = re.sub(r"^#+\s*", "", clean_plain).strip()
            if lvl_txt.lower() != report_title.strip().lower():
                doc.add_heading(lvl_txt, level=1)
        elif line.startswith(("- ", "* ")):
            doc.add_paragraph(clean_plain[2:].strip(), style="List Bullet")
        elif re.match(r"^\d+\.\s+", line):
            doc.add_paragraph(re.sub(r"^\d+\.\s+", "", clean_plain), style="List Number")
        else:
            doc.add_paragraph(clean_plain)

    if items:
        doc.add_heading("Monitored Source Appendix", level=2)
        for idx_s, it in enumerate(list(items)[:25], 1):
            hl = str(it.get("headline_en") or it.get("title") or "Item").strip()[:160]
            src = str(it.get("source") or "")
            cat = str(it.get("category") or "")
            tone = str(it.get("sentiment") or "Neutral")
            lk = str(it.get("link") or "")
            p = doc.add_paragraph(
                f"[{idx_s}] {hl} — {src} ({cat} | {tone})" + (f" | {lk}" if lk else "")
            )
            for r in p.runs:
                r.font.size = Pt(8.5)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_report_html(
    report_title: str,
    report_markdown: str,
    timeframe_label: str,
    engine_label: str,
    snap: Dict[str, Any],
    items: Sequence[Dict[str, Any]],
) -> str:
    """Builds a clean, print-ready executive HTML briefing."""
    body_parts: List[str] = []
    in_list = False
    for raw_line in (report_markdown or "").splitlines():
        line = raw_line.strip()
        if not line:
            if in_list:
                body_parts.append("</ul>")
                in_list = False
            continue
        esc = html.escape(line)
        esc = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc)
        esc = re.sub(r"\*(.+?)\*", r"<em>\1</em>", esc)
        esc = re.sub(r"`(.+?)`", r"<code>\1</code>", esc)
        if line.startswith(("- ", "* ")):
            if not in_list:
                body_parts.append("<ul>")
                in_list = True
            body_parts.append(f"<li>{esc[2:].strip()}</li>")
        else:
            if in_list:
                body_parts.append("</ul>")
                in_list = False
            if line.startswith("### "):
                body_parts.append(f"<h3>{esc[4:].strip()}</h3>")
            elif line.startswith("## "):
                body_parts.append(f"<h2>{esc[3:].strip()}</h2>")
            elif line.startswith("# "):
                body_parts.append(f"<h2>{esc[2:].strip()}</h2>")
            else:
                body_parts.append(f"<p>{esc}</p>")
    if in_list:
        body_parts.append("</ul>")

    src_rows = "".join(
        f"<li><strong>[{idx}]</strong> {html.escape(str(it.get('headline_en') or it.get('title') or '')[:160])} "
        f"— <em>{html.escape(str(it.get('source') or ''))}</em> "
        f"({html.escape(str(it.get('category') or ''))} · {html.escape(str(it.get('sentiment') or 'Neutral'))})</li>"
        for idx, it in enumerate(list(items)[:25], 1)
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>{html.escape(report_title)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; max-width: 860px; margin: 36px auto; padding: 0 24px; color: #1d1d1f; line-height: 1.58; }}
  h1 {{ font-size: 1.75rem; margin-bottom: 4px; color: #0f172a; }}
  .meta {{ color: #64748b; font-size: 0.88rem; margin-bottom: 20px; padding-bottom: 12px; border-bottom: 1px solid #e2e8f0; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 24px; }}
  .kpi {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 12px; }}
  .kpi-lbl {{ font-size: 0.75rem; color: #64748b; text-transform: uppercase; letter-spacing: 0.03em; }}
  .kpi-val {{ font-size: 1.15rem; font-weight: 700; color: #0f172a; margin-top: 4px; }}
  h2 {{ font-size: 1.25rem; margin-top: 24px; color: #0f172a; border-bottom: 1px solid #f1f5f9; padding-bottom: 4px; }}
  h3 {{ font-size: 1.05rem; margin-top: 18px; color: #1e293b; }}
  code {{ background: #f1f5f9; padding: 1px 5px; border-radius: 4px; font-size: 0.86em; }}
  .sources {{ margin-top: 28px; padding-top: 16px; border-top: 1px solid #e2e8f0; font-size: 0.86rem; color: #334155; }}
</style>
</head>
<body>
  <h1>{html.escape(report_title)}</h1>
  <div class="meta">Window: {html.escape(timeframe_label)} &middot; Engine: {html.escape(_honest_report_engine_label(engine_label))} &middot; Monitored Evidence: {len(items)} items</div>
  <div class="kpi-grid">
    <div class="kpi"><div class="kpi-lbl">Geopolitical Share</div><div class="kpi-val">{snap.get('geo_count', 0)} ({snap.get('geo_share_pct', 0)}%)</div></div>
    <div class="kpi"><div class="kpi-lbl">India / China Tracks</div><div class="kpi-val">IN {snap.get('india_count', 0)} &middot; CN {snap.get('china_count', 0)}</div></div>
    <div class="kpi"><div class="kpi-lbl">Media Tone Index</div><div class="kpi-val">{snap.get('media_sentiment_index', 0):+d} / 100</div></div>
    <div class="kpi"><div class="kpi-lbl">Social Sentiment</div><div class="kpi-val">{snap.get('social_sentiment_index', 0):+d} / 100</div></div>
  </div>
  {"".join(body_parts)}
  <div class="sources"><h3>Referenced Monitored Sources</h3><ul>{src_rows}</ul></div>
</body>
</html>"""


def export_report_csv(items: Sequence[Dict[str, Any]]) -> str:
    """Exports the filtered analytical evidence dataset as UTF-8 CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Stream", "Platform", "Category", "Sentiment_Tone", "Source", "Headline_or_Post", "Timestamp", "Themes", "URL"])
    for it in items:
        writer.writerow([
            it.get("stream", ""),
            it.get("platform", ""),
            it.get("category", ""),
            it.get("sentiment", ""),
            it.get("source", ""),
            re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip(),
            it.get("timestamp", ""),
            "; ".join(it.get("themes") or []),
            it.get("link", ""),
        ])
    return buf.getvalue()


def export_report_txt(
    report_title: str,
    report_markdown: str,
    timeframe_label: str,
    engine_label: str,
) -> str:
    """Formats a clean plain-text / WhatsApp-ready briefing."""
    clean = re.sub(r"^#{1,4}\s*(.+)$", r"*\1*", report_markdown or "", flags=re.MULTILINE)
    clean = re.sub(r"\*\*(.+?)\*\*", r"*\1*", clean)
    header = f"*{report_title.upper()}*\nWindow: {timeframe_label} | {_honest_report_engine_label(engine_label)}\n" + ("─" * 36) + "\n\n"
    return header + clean.strip()
