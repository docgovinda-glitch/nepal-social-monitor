import datetime
import io
import os
import sys
import unittest
from pathlib import Path

from docx import Document
from docx.shared import RGBColor

PROJECT_ROOT = Path(__file__).resolve().parent.parent

LIVE_SUPABASE_CONFIGURED = bool(os.environ.get("SUPABASE_DB_PASSWORD") or os.environ.get("SUPABASE_MANAGEMENT_TOKEN"))
requires_live_supabase = unittest.skipUnless(LIVE_SUPABASE_CONFIGURED, "requires live Supabase credentials")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault("APP_PASSWORD", "PIC@55")

import app as nepal_app
import executive_docx_exporter as exporter
import nepal_config as cfg
import nepal_fetcher as fetcher


class UnifiedTaxonomyAndAssignmentTests(unittest.TestCase):
    def test_exact_seven_plus_two_taxonomy_and_aliases(self):
        self.assertEqual(
            cfg.DIGEST_CATEGORIES,
            [
                "India in Nepal",
                "China in Nepal",
                "Bangladesh in Nepal",
                "Pakistan in Nepal",
                "Nepal Internal",
                "Nepal-External",
                "Economy",
            ],
        )
        self.assertEqual(cfg.NON_DIGEST_CATEGORIES, ["International News", "Uncategorized"])
        self.assertEqual(cfg.canonical_category("India Section"), "India in Nepal")
        self.assertEqual(cfg.canonical_category("Nepal – Internal Politics"), "Nepal Internal")
        self.assertEqual(cfg.canonical_category("Nepal – External Relations (Others)"), "Nepal-External")
        self.assertEqual(cfg.canonical_category("Nepal – Economy"), "Economy")
        self.assertEqual(cfg.canonical_category("Nepal – Others"), "Uncategorized")
        self.assertEqual(cfg.canonical_category("NEPAL-INTERNAL POLITICS"), "Nepal Internal")

    def test_improved_assignment_for_internal_external_economy_and_non_digest(self):
        # Domestic sports, education, health, and culture map to Nepal Internal
        res_sports = fetcher.classify_article_editorial(
            "Nepal Premier League kicks off at TU Cricket Ground in Kirtipur",
            "Cricket Association of Nepal finalized matches featuring Rohit Paudel.",
            "OnlineKhabar (EN)",
        )
        self.assertEqual(res_sports["primary_section"], "Nepal Internal")

        res_edu = fetcher.classify_article_editorial(
            "Tribhuvan University announces new semester exam schedule",
            "Education Ministry coordinated with universities across Kathmandu.",
            "The Kathmandu Post",
        )
        self.assertEqual(res_edu["primary_section"], "Nepal Internal")

        res_health = fetcher.classify_article_editorial(
            "Dengue prevention drive launched at Teaching Hospital and Bir Hospital",
            "Health Ministry mobilised clinics in Kathmandu valley.",
            "The Himalayan Times",
        )
        self.assertEqual(res_health["primary_section"], "Nepal Internal")

        # Pure third-country domestic news with NO Nepal context goes to International News (not Bangladesh in Nepal / Economy)
        res_dhaka_dom = fetcher.classify_article_editorial(
            "Dhaka court reviews municipal transport petition",
            "Muhammad Yunus chaired an internal administrative briefing in Dhaka.",
            "World Desk",
        )
        self.assertEqual(res_dhaka_dom["primary_section"], "International News")

        res_wallst = fetcher.classify_article_editorial(
            "Wall Street slides after Federal Reserve signals slower rate cuts",
            "Nasdaq and S&P 500 declined on Wednesday.",
            "Global Wire",
        )
        self.assertEqual(res_wallst["primary_section"], "International News")

        # Nepal macroeconomy / capital market goes to Economy
        res_nepse = fetcher.classify_article_editorial(
            "NEPSE index rises as NRB updates monetary policy liquidity tool",
            "SEBON approved two hydropower IPO issues in Kathmandu.",
            "MyRepublica",
        )
        self.assertEqual(res_nepse["primary_section"], "Economy")

        # Nepal regional / multilateral UN news goes to Nepal-External
        res_un = fetcher.classify_article_editorial(
            "Nepal calls for LDC graduation support at United Nations General Assembly",
            "Foreign Ministry delegates engaged SAARC and BIMSTEC partners on climate adaptation.",
            "The Rising Nepal",
        )
        self.assertEqual(res_un["primary_section"], "Nepal-External")

        # Ambiguous noise falls into Uncategorized
        res_uncat = fetcher.classify_article_editorial(
            "Evening horoscope and weekend photo gallery",
            "Readers shared miscellaneous lifestyle notes.",
            "Local Portal",
        )
        self.assertEqual(res_uncat["primary_section"], "Uncategorized")


class ExecutiveDocxRedesignUnitTests(unittest.TestCase):
    def test_deterministic_three_tier_resolution_prevents_keyword_hijack(self):
        # Confident 'India in Nepal' article mentioning 'Dhaka' once in summary MUST stay INDIA IN NEPAL
        art = {
            "primary_section": "India in Nepal",
            "structured_category": "India in Nepal",
            "low_confidence": False,
            "title": "India and Nepal review Pancheshwar hydro framework in New Delhi",
            "summary": "Envoys also noted regional grid lessons similar to Dhaka discussions.",
        }
        cat, prov = exporter.resolve_digest_category(art)
        self.assertEqual(cat, "India in Nepal")
        self.assertEqual(prov, "app_category")
        self.assertEqual(exporter.classify_article_to_reference_section(art), "INDIA IN NEPAL")

        # Manual override always wins over app category
        overridden = dict(art, digest_section_override="Economy")
        o_cat, o_prov = exporter.resolve_digest_category(overridden)
        self.assertEqual(o_cat, "Economy")
        self.assertEqual(o_prov, "manual")
        self.assertEqual(exporter.classify_article_to_reference_section(overridden), "ECONOMY")

        # Non-digest buckets return (None, "non_digest")
        for bucket in ("International News", "Uncategorized"):
            nd_cat, nd_prov = exporter.resolve_digest_category({"primary_section": bucket, "title": "Misc"})
            self.assertIsNone(nd_cat)
            self.assertEqual(nd_prov, "non_digest")

    def test_long_articles_not_truncated_and_inbody_subhead_unbolded(self):
        long_paragraphs = [f"Paragraph {idx}: Detailed development policy coverage in Nepal." for idx in range(1, 13)]
        subhead_line = "Strategic investment in regional airports expands across Nepal"
        long_paragraphs.insert(4, subhead_line)
        body_text = "\n\n".join(long_paragraphs)

        cleaned = exporter._clean_article_paragraphs(body_text, fallback_title="Aviation plan expands")
        self.assertEqual(len(cleaned), 13)

        docx_bytes = exporter.generate_executive_word_digest(
            articles=[
                {
                    "title": "Aviation plan expands",
                    "source": "MyRepublica",
                    "url": "https://example.com/aviation",
                    "primary_section": "Nepal Internal",
                    "text": body_text,
                    "related_links": [
                        "https://example.com/aviation-rel-1",
                        "https://example.com/aviation-rel-2",
                    ],
                }
            ],
            report_date=datetime.datetime(2026, 11, 26, 12, 0),
        )

        doc = Document(io.BytesIO(docx_bytes))
        sec = doc.sections[0]
        self.assertAlmostEqual(sec.page_width.inches, 8.264, places=2)
        self.assertAlmostEqual(sec.page_height.inches, 11.694, places=2)

        paras = doc.paragraphs
        texts = [p.text for p in paras]

        self.assertTrue(any("NEPAL DAILY NEWS DIGEST" in t for t in texts))
        self.assertIn("NEPAL-INTERNAL", texts)
        self.assertNotIn("NEPAL-INTERNAL POLITICS", texts)

        sec_para = next(p for p in paras if p.text == "NEPAL-INTERNAL")
        self.assertTrue(sec_para.runs[0].bold)
        self.assertEqual(sec_para.runs[0].font.color.rgb, RGBColor(0xFF, 0x00, 0x00))

        subhead_para = next(p for p in paras if p.text == subhead_line)
        self.assertFalse(bool(subhead_para.runs[0].bold))

        for idx in range(1, 13):
            self.assertTrue(any(f"Paragraph {idx}:" in t for t in texts))

        more_idx = texts.index("More related news:")
        self.assertEqual(texts[more_idx + 1], "https://example.com/aviation-rel-1")
        self.assertEqual(texts[more_idx + 2], "https://example.com/aviation-rel-2")

    def test_trending_cap_custom_trending_and_multiformat_exports(self):
        sample_articles = [
            {
                "title": f"Headline number {i} on national policy",
                "source": "OnlineKhabar (EN)",
                "link": f"https://example.com/item-{i}",
                "primary_section": "Nepal Internal",
                "text": f"Summary body paragraph for headline {i} with detailed context in Nepal.",
            }
            for i in range(1, 9)
        ]

        default_bytes = exporter.generate_executive_word_digest(
            articles=sample_articles,
            report_date=datetime.datetime(2026, 11, 26, 12, 0),
        )
        default_doc = Document(io.BytesIO(default_bytes))
        default_texts = [p.text for p in default_doc.paragraphs]
        trend_idx = default_texts.index(exporter.TRENDING_SECTION_TITLE)
        auto_trending = [t for t in default_texts[trend_idx + 1 :] if t.strip()]
        self.assertEqual(len(auto_trending), 6)

        custom_picks = [
            "Pinned Trending Alpha Story",
            "Pinned Trending Beta Story",
        ]
        custom_bytes = exporter.generate_executive_word_digest(
            articles=sample_articles,
            report_date=datetime.datetime(2026, 11, 26, 12, 0),
            trending_headlines=custom_picks,
        )
        custom_doc = Document(io.BytesIO(custom_bytes))
        custom_texts = [p.text for p in custom_doc.paragraphs]
        custom_idx = custom_texts.index(exporter.TRENDING_SECTION_TITLE)
        rendered_trending = [t for t in custom_texts[custom_idx + 1 :] if t.strip()]
        self.assertEqual(rendered_trending, custom_picks)

        md_out, html_out = exporter.generate_digest_markdown_and_html(
            articles=sample_articles[:2],
            report_date=datetime.datetime(2026, 11, 26, 12, 0),
            trending_headlines=custom_picks,
        )
        self.assertIn("# NEPAL DAILY NEWS DIGEST", md_out)
        self.assertIn("NEPAL-INTERNAL", md_out)
        self.assertIn("Pinned Trending Alpha Story", html_out)

    def test_manual_cross_section_linking_text_overrides_and_fingerprint(self):
        raw_main = {
            "title": "Primary China Belt and Road meeting held in Kathmandu",
            "source_label": "MyRepublica",
            "published_iso": "2026-11-26T10:00:00+05:45",
            "link": "https://example.com/china-main",
            "primary_section": "China in Nepal",
            "summary": "Initial brief summary.",
        }
        raw_child = {
            "title": "Follow-up commentary from border trade delegates",
            "source_label": "Ratopati (EN)",
            "published_iso": "2026-11-26T11:00:00+05:45",
            "link": "https://example.com/economy-child",
            "primary_section": "Economy",
            "summary": "Delegate remarks.",
        }
        selected_items = [
            {
                "title": raw_main["title"],
                "source_label": raw_main["source_label"],
                "published_iso": raw_main["published_iso"],
                "link": raw_main["link"],
                "app_category": "China in Nepal",
                "digest_section": "CHINA IN NEPAL",
                "stream": "Nepali Media",
                "raw_item": raw_main,
            },
            {
                "title": raw_child["title"],
                "source_label": raw_child["source_label"],
                "published_iso": raw_child["published_iso"],
                "link": raw_child["link"],
                "app_category": "Economy",
                "digest_section": "ECONOMY",
                "stream": "Nepali Media",
                "raw_item": raw_child,
            },
        ]
        grouped = nepal_app._group_related_export_items(
            selected_items,
            manual_parent_overrides={"https://example.com/economy-child": "https://example.com/china-main"},
        )
        self.assertEqual(len(grouped), 2)
        self.assertFalse(grouped[0]["is_related_child"])
        self.assertTrue(grouped[1]["is_related_child"])
        self.assertEqual(grouped[1]["parent_link"], "https://example.com/china-main")

        overrides = {
            "https://example.com/china-main": {
                "title": "Edited BRI Headline",
                "source": "MyRepublica Edited",
                "body": "First edited paragraph.\n\nSecond edited paragraph.",
            }
        }
        built = nepal_app._build_docx_articles_from_selection(grouped, merge_related=True, text_overrides=overrides)
        self.assertEqual(len(built), 1)
        main = built[0]
        self.assertEqual(main["title"], "Edited BRI Headline")
        self.assertEqual(main["source"], "MyRepublica Edited")
        self.assertEqual(main["digest_section"], "CHINA IN NEPAL")
        self.assertEqual(main["full_content"], "First edited paragraph.\n\nSecond edited paragraph.")
        self.assertEqual(main["related_links"], ["https://example.com/economy-child"])

        fp1 = nepal_app._compute_digest_fingerprint(selected_items, ["H1"], overrides, {}, datetime.datetime(2026, 11, 26))
        fp2 = nepal_app._compute_digest_fingerprint(selected_items, ["H1"], overrides, {}, datetime.datetime(2026, 11, 26))
        self.assertEqual(fp1, fp2)


class AnalyticsExportWorkbenchAppTest(unittest.TestCase):
    @requires_live_supabase
    def test_organize_digest_filters_and_all_four_views(self):
        from unittest import mock
        from streamlit.testing.v1 import AppTest

        with mock.patch("nepal_fetcher.batch_fetch_full_content", side_effect=lambda arts, **kw: arts), \
             mock.patch("nepal_summarizer._translate_ne_to_en", side_effect=lambda txt, **kw: f"Translated: {str(txt)[:40]}" if txt else ""):
            at = AppTest.from_file(str(PROJECT_ROOT / "app.py"), default_timeout=45)
            at.run()
            self.assertEqual(len(at.exception), 0)

            at.text_input[0].set_value("admin")
            at.text_input[1].set_value("PIC@55")
            at.button[0].click().run()
            self.assertEqual(len(at.exception), 0)
            self.assertTrue(at.session_state["authenticated"])

            at.session_state["app_nav_section"] = "Analytics & Export"
            at.run()
            self.assertEqual(len(at.exception), 0)
            self.assertEqual(at.session_state["univ_export_view"], "Organize Digest")

            # Verify Organize Digest / Export filter strip has ONLY Stream and Language (no WhatsApp/Keyword/Section filter)
            seg_keys = {s.key for s in at.segmented_control if s.key}
            self.assertIn("univ_stream_filter", seg_keys)
            self.assertIn("univ_lang_filter", seg_keys)
            sb_keys = {s.key for s in at.selectbox if s.key}
            self.assertNotIn("univ_cat_filter", sb_keys)
            self.assertNotIn("univ_wa_filter", sb_keys)
            ti_keys = {t.key for t in at.text_input if t.key}
            self.assertNotIn("univ_kw_filter", ti_keys)

            # Verify active organize section belongs to the 7 Digest Categories and stays sticky on click
            active_cat_before = at.session_state["univ_active_cat"] if "univ_active_cat" in at.session_state else None
            self.assertIn(active_cat_before, cfg.DIGEST_CATEGORIES + [None])

            star_btns = [b for b in at.button if b.key and b.key.startswith("univ_org_trend_")]
            if star_btns:
                star_btns[0].click().run()
                self.assertEqual(len(at.exception), 0)
                self.assertEqual(at.session_state["univ_export_view"], "Organize Digest")
                self.assertEqual(at.session_state["univ_active_cat"], active_cat_before)

            # Filter by Stream & Language cleanly
            at.segmented_control(key="univ_stream_filter").set_value("Indian Press").run()
            self.assertEqual(len(at.exception), 0)
            at.segmented_control(key="univ_lang_filter").set_value("English").run()
            self.assertEqual(len(at.exception), 0)

            # Switch across Bulk Grid, Analytics, and Preview & Export
            for view_name in ("Bulk Grid", "Analytics", "Preview & Export"):
                at.segmented_control(key="univ_export_view").set_value(view_name).run()
                self.assertEqual(len(at.exception), 0, f"Exception in {view_name}: {at.exception}")
                self.assertEqual(at.session_state["univ_export_view"], view_name)

            prep_btns = [b for b in at.button if b.key == "btn_prep_univ_docx"]
            if prep_btns:
                prep_btns[0].click().run()
                self.assertEqual(len(at.exception), 0)
                if "docx_bytes_univ" in at.session_state and at.session_state["docx_bytes_univ"]:
                    doc = Document(io.BytesIO(at.session_state["docx_bytes_univ"]))
                    self.assertTrue(any("NEPAL DAILY NEWS DIGEST" in p.text for p in doc.paragraphs))


if __name__ == "__main__":
    unittest.main()
