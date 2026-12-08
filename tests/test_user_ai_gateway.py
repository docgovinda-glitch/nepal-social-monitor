"""
Unit tests for per-user Local Vulkan AI gating, caching, circuit-breaker cooldown,
and automatic deterministic LexRank fallback.
"""

import unittest
from unittest.mock import patch

import nepal_ai
from nepal_summarizer import generate_on_demand_news_brief


class TestUserAiGateway(unittest.TestCase):
    def setUp(self):
        nepal_ai._record_ai_success()
        with nepal_ai._L1_CACHE_LOCK:
            nepal_ai._L1_CACHE.clear()

    def test_non_ai_user_is_denied_and_falls_back_to_lexrank(self):
        restricted_user = {"id": 42, "username": "viewer1", "role": "user"}
        with patch("auth_store.get_user_ai_config") as mock_cfg:
            mock_cfg.return_value = {
                "user_id": 42,
                "ai_enabled": False,
                "daily_request_limit": 100,
                "allow_briefs": True,
                "allow_qa": True,
                "allow_digest": True,
                "calls_24h": 0,
            }
            acc = nepal_ai.check_user_ai_access(restricted_user, feature="brief")
            self.assertFalse(acc["allowed"])
            self.assertEqual(acc["reason"], "ai_disabled_for_user")

            sample = {
                "canonical_id": "unit_fallback_en_1",
                "title": "Nepal Rastra Bank keeps policy rate unchanged in monetary review",
                "summary": (
                    "Nepal Rastra Bank kept the policy rate unchanged at 5 percent during its mid-term review. "
                    "Officials cited comfortable foreign exchange reserves and easing consumer inflation across Kathmandu."
                ),
                "full_content": (
                    "Nepal Rastra Bank kept the policy rate unchanged at 5 percent during its mid-term review on Tuesday. "
                    "Officials cited comfortable foreign exchange reserves and easing consumer inflation across Kathmandu."
                ),
                "source": "The Kathmandu Post",
                "language": "English",
                "link": "https://kathmandupost.com/money/2026/12/08/nrb-policy-rate",
            }
            with (
                patch("nepal_fetcher.extract_article_full_text", return_value=""),
                patch("nepal_news_store.hydrate_article_full_content"),
                patch("nepal_summarizer.find_related_same_stream_articles", return_value=[]),
            ):
                out = generate_on_demand_news_brief(sample, user=restricted_user)
            self.assertTrue(out["ok"])
            self.assertFalse(out.get("ai_powered", False))
            self.assertIn("Nepal Rastra Bank", out["content"])

    def test_daily_request_limit_enforced(self):
        capped_user = {"id": 7, "username": "analyst7", "role": "user"}
        with patch("auth_store.get_user_ai_config") as mock_cfg:
            mock_cfg.return_value = {
                "user_id": 7,
                "ai_enabled": True,
                "daily_request_limit": 25,
                "allow_briefs": True,
                "allow_qa": True,
                "allow_digest": True,
                "calls_24h": 25,
            }
            acc = nepal_ai.check_user_ai_access(capped_user, feature="qa")
            self.assertFalse(acc["allowed"])
            self.assertEqual(acc["reason"], "daily_limit_reached")

    def test_ai_news_brief_uses_cache_on_second_call(self):
        ai_user = {"id": 3, "username": "editor3", "role": "user"}
        with (
            patch("auth_store.get_user_ai_config") as mock_cfg,
            patch("nepal_ai._call_local_chat_completion") as mock_llm,
            patch("nepal_ai._save_cached_response") as mock_save_db,
            patch("nepal_ai._log_ai_usage"),
        ):
            mock_cfg.return_value = {
                "user_id": 3,
                "ai_enabled": True,
                "daily_request_limit": 100,
                "allow_briefs": True,
                "allow_qa": True,
                "allow_digest": True,
                "calls_24h": 2,
            }
            mock_llm.return_value = {
                "ok": True,
                "text": '{"headline_english": "Nepal exports 40 MW hydro power to Bangladesh", "brief": "Nepal Electricity Authority began exporting 40 MW of hydropower to Bangladesh via Indian transmission lines. Officials stated the tripartite deal strengthens regional clean energy trade."}',
                "prompt_tokens": 180,
                "completion_tokens": 48,
                "latency_ms": 950,
            }

            def _save_l1_only(ckey, feature, item_id, payload):
                with nepal_ai._L1_CACHE_LOCK:
                    nepal_ai._L1_CACHE[ckey] = dict(payload)

            mock_save_db.side_effect = _save_l1_only

            r1 = nepal_ai.generate_ai_news_brief(
                raw_title="नेपालले बङ्गलादेशमा ४० मेगावाट बिजुली पठायो",
                source_text="नेपाल विद्युत् प्राधिकरणले भारतीय प्रसारण लाइन हुँदै ४० मेगावाट बिजुली निर्यात सुरु गरेको छ।",
                source_name="Setopati",
                item_id="art_cache_test_1",
                user=ai_user,
            )
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["cached"])
            self.assertEqual(mock_llm.call_count, 1)

            r2 = nepal_ai.generate_ai_news_brief(
                raw_title="नेपालले बङ्गलादेशमा ४० मेगावाट बिजुली पठायो",
                source_text="नेपाल विद्युत् प्राधिकरणले भारतीय प्रसारण लाइन हुँदै ४० मेगावाट बिजुली निर्यात सुरु गरेको छ।",
                source_name="Setopati",
                item_id="art_cache_test_1",
                user=ai_user,
            )
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["cached"])
            self.assertEqual(mock_llm.call_count, 1)

    def test_circuit_breaker_falls_back_cleanly_when_gpu_offline(self):
        admin_user = {"id": 0, "username": "admin", "role": "admin"}
        nepal_ai._record_ai_failure("ConnectError")
        nepal_ai._record_ai_failure("ConnectError")
        self.assertTrue(nepal_ai.is_ai_circuit_open())

        sample = {
            "canonical_id": "unit_cb_offline_1",
            "title": "Parliament committee debates new infrastructure bill in Singha Durbar",
            "summary": (
                "Lawmakers in Singha Durbar reviewed clauses of the national infrastructure bill on Monday. "
                "Committee members requested clearer procurement timelines from the Physical Infrastructure Ministry."
            ),
            "full_content": (
                "Lawmakers in Singha Durbar reviewed clauses of the national infrastructure bill on Monday. "
                "Committee members requested clearer procurement timelines from the Physical Infrastructure Ministry."
            ),
            "source": "MyRepublica",
            "language": "English",
            "link": "https://myrepublica.nagariknetwork.com/news/infra-bill-2026",
        }
        with (
            patch("nepal_fetcher.extract_article_full_text", return_value=""),
            patch("nepal_news_store.hydrate_article_full_content"),
            patch("nepal_summarizer.find_comprehensive_related_articles", return_value=[]),
            patch("nepal_ai._is_cf_ai_configured", return_value=False),
            patch("nepal_ai._get_cached_response", return_value=None),
        ):
            out = generate_on_demand_news_brief(sample, user=admin_user)
        self.assertTrue(out["ok"])
        self.assertFalse(out.get("ai_powered", False))
        self.assertIn("Singha Durbar", out["content"])

    def test_indian_borderline_triage_and_uncategorized_reclassify(self):
        ai_user = {"id": 5, "username": "analyst5", "role": "user"}
        with (
            patch("auth_store.get_user_ai_config") as mock_cfg,
            patch("nepal_ai._call_local_chat_completion") as mock_llm,
            patch("nepal_ai._save_cached_response"),
            patch("nepal_ai._log_ai_usage"),
        ):
            mock_cfg.return_value = {
                "user_id": 5,
                "ai_enabled": True,
                "daily_request_limit": 100,
                "allow_briefs": True,
                "allow_qa": True,
                "allow_digest": True,
                "calls_24h": 0,
            }
            mock_llm.return_value = {
                "ok": True,
                "text": '{"verdict": "excluded", "reason": "Domestic Uttar Pradesh weather bulletin mentioning Nepal border in passing."}',
                "prompt_tokens": 120,
                "completion_tokens": 25,
                "latency_ms": 400,
            }
            t_res = nepal_ai.triage_indian_borderline_article(
                title="Heavy fog disrupts trains across Uttar Pradesh near Nepal border",
                summary="Fog delayed several trains in Lucknow and Gorakhpur.",
                source="Amar Ujala",
                item_id="ind_border_1",
                user=ai_user,
            )
            self.assertTrue(t_res["ok"])
            self.assertEqual(t_res["verdict"], "excluded")

            from nepal_fetcher import reclassify_uncategorized_with_ai
            mock_llm.return_value = {
                "ok": True,
                "text": '{"category": "Economy", "reason": "Covers Nepal central bank monetary policy and liquidity."}',
                "prompt_tokens": 110,
                "completion_tokens": 22,
                "latency_ms": 380,
            }
            rc_res = reclassify_uncategorized_with_ai(
                {
                    "canonical_id": "uncat_1",
                    "title": "Central bank adjusts repo rate to manage banking liquidity",
                    "summary": "Commercial banks welcomed the move.",
                    "primary_section": "Uncategorized",
                    "source": "eKantipur",
                },
                user=ai_user,
            )
            self.assertTrue(rc_res["ok"])
            self.assertTrue(rc_res["changed"])
            self.assertEqual(rc_res["category"], "Economy")

    def test_social_sentiment_vetting_and_whatsapp_roundup(self):
        ai_user = {"id": 6, "username": "admin6", "role": "admin"}
        with (
            patch("auth_store.get_user_ai_config") as mock_cfg,
            patch("nepal_ai._call_local_chat_completion") as mock_llm,
            patch("nepal_ai._save_cached_response"),
            patch("nepal_ai._log_ai_usage"),
        ):
            mock_cfg.return_value = {
                "user_id": 6,
                "ai_enabled": True,
                "daily_request_limit": 0,
                "allow_briefs": True,
                "allow_qa": True,
                "allow_digest": True,
                "calls_24h": 0,
            }
            from nepal_x_scanner import verify_x_post_sentiment_with_ai
            mock_llm.return_value = {
                "ok": True,
                "text": '{"sentiment": "Neutral", "is_sarcasm_or_rhetoric": true, "reason": "Sarcastic political commentary rather than an actual crisis."}',
                "prompt_tokens": 100,
                "completion_tokens": 24,
                "latency_ms": 350,
            }
            s_res = verify_x_post_sentiment_with_ai(
                {"id": "x_senti_1", "text": "Great, another committee to probe the same old scam!", "sentiment": "Alert / Critical"},
                user=ai_user,
            )
            self.assertTrue(s_res["ok"])
            self.assertTrue(s_res["changed"])
            self.assertEqual(s_res["sentiment"], "Neutral")
            self.assertTrue(s_res["is_sarcasm_or_rhetoric"])

            mock_llm.return_value = {
                "ok": True,
                "text": '{"category": "Political Analysts", "role": "Foreign Policy Analyst", "profile_brief": "Kathmandu-based analyst writing on South Asian diplomacy.", "nepal_relevant": true, "risk_note": "Clean"}',
                "prompt_tokens": 130,
                "completion_tokens": 35,
                "latency_ms": 420,
            }
            v_res = nepal_ai.vet_pending_social_account(
                handle="nepal_analyst_test",
                name="Test Analyst",
                platform="x",
                sample_posts=["India-Nepal power trade summit opens in Kathmandu today."],
                user=ai_user,
            )
            self.assertTrue(v_res["ok"])
            self.assertEqual(v_res["category"], "Political Analysts")
            self.assertTrue(v_res["nepal_relevant"])

            # WhatsApp roundup deterministic fallback when user is restricted
            restricted_user = {"id": 99, "username": "viewer99", "role": "user"}
            mock_cfg.return_value = {"user_id": 99, "ai_enabled": False, "daily_request_limit": 100, "calls_24h": 0}
            wa_res = nepal_ai.generate_whatsapp_roundup_draft(
                items=[{"title": "Parliament passes finance bill", "source": "Setopati", "app_category": "Economy", "link": "https://setopati.com/1"}],
                period_label="Morning",
                user=restricted_user,
            )
            self.assertTrue(wa_res["ok"])
            self.assertFalse(wa_res["ai_powered"])
            self.assertIn("NEPAL MORNING BRIEFING", wa_res["draft_text"])

    def test_idle_gpu_sweep_respects_interactive_users_and_chunked_translation(self):
        import time as _time
        import nepal_news_scheduler

        # 1. If an interactive call just ran, background sweep must yield immediately
        nepal_ai._LAST_INTERACTIVE_AI_TS = _time.time()
        self.assertFalse(nepal_ai.is_gpu_idle_for_background(idle_secs=15.0))
        self.assertEqual(nepal_news_scheduler.run_ai_low_confidence_reclassification_sweep(batch_size=3), 0)

        # 2. Chunked Read-in-App translation splits long Nepali paragraphs safely
        ai_user = {"id": 8, "username": "reader8", "role": "user"}
        long_paras = [("नेपालको अर्थतन्त्र सुधारका लागि राष्ट्र बैंकले नयाँ नीति सार्वजनिक गरेको छ। " * 12).strip() for _ in range(3)]
        with (
            patch("auth_store.get_user_ai_config") as mock_cfg,
            patch("nepal_ai._call_local_chat_completion") as mock_llm,
            patch("nepal_ai._save_cached_response"),
            patch("nepal_ai._log_ai_usage"),
        ):
            mock_cfg.return_value = {
                "user_id": 8,
                "ai_enabled": True,
                "daily_request_limit": 100,
                "allow_briefs": True,
                "allow_qa": True,
                "allow_digest": True,
                "calls_24h": 0,
            }
            mock_llm.side_effect = [
                {"ok": True, "text": "NRB unveils new policy for economic reform", "prompt_tokens": 30, "completion_tokens": 12, "latency_ms": 200},
                {"ok": True, "text": "Nepal Rastra Bank unveiled a new policy to support economic reform.", "prompt_tokens": 200, "completion_tokens": 40, "latency_ms": 300},
                {"ok": True, "text": "Commercial banks welcomed the liquidity measures.", "prompt_tokens": 200, "completion_tokens": 35, "latency_ms": 300},
                {"ok": True, "text": "Analysts expect inflation to moderate this quarter.", "prompt_tokens": 200, "completion_tokens": 35, "latency_ms": 300},
            ]
            tr_res = nepal_ai.translate_article_chunked_ai(
                raw_title="नेपाल राष्ट्र बैंकको नयाँ नीति",
                paragraphs=long_paras,
                source_lang="ne",
                item_id="fulltext_chunk_test_1",
                user=ai_user,
            )
            self.assertTrue(tr_res["ok"])
            self.assertEqual(tr_res["translated_title"], "NRB unveils new policy for economic reform")
            self.assertIn("Nepal Rastra Bank", tr_res["translated_text"])
            self.assertGreaterEqual(mock_llm.call_count, 2)

    def test_background_reclassify_does_not_stamp_interactive_timestamp(self):
        nepal_ai._LAST_INTERACTIVE_AI_TS = 0.0
        with (
            patch("nepal_ai.httpx.Client") as mock_client,
            patch("nepal_ai._save_cached_response"),
            patch("nepal_ai._log_ai_usage"),
        ):
            mock_resp = mock_client.return_value.__enter__.return_value.post.return_value
            mock_resp.raise_for_status.return_value = None
            mock_resp.json.return_value = {
                "choices": [{"message": {"content": '{"category": "Economy", "reason": "Banking news"}'}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 12},
            }
            res = nepal_ai.reclassify_uncategorized_story(
                title="Central bank updates liquidity ratio",
                summary="Nepal Rastra Bank issued a circular.",
                item_id="bg_sweep_no_stamp_1",
                user={"id": 0, "username": "scheduler", "role": "admin"},
                interactive=False,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["category"], "Economy")
            self.assertEqual(nepal_ai._LAST_INTERACTIVE_AI_TS, 0.0)

    def test_remote_tunnel_and_bearer_auth_headers(self):
        import os

        self.assertFalse(nepal_ai.is_local_ai_remote("http://127.0.0.1:8081/v1"))
        self.assertFalse(nepal_ai.is_local_ai_remote("http://localhost:8081/v1"))
        self.assertTrue(nepal_ai.is_local_ai_remote("https://gpu-tunnel.example.com/v1"))

        with patch.dict(os.environ, {"LOCAL_AI_API_KEY": "secret_test_token_123"}):
            self.assertEqual(nepal_ai._ai_request_headers(), {"Authorization": "Bearer secret_test_token_123"})

        with patch.dict(os.environ, {"LOCAL_AI_BASE_URL": "https://gpu-tunnel.example.com/v1"}):
            ok_start, msg_start = nepal_ai.start_local_ai_server_background()
            ok_stop, msg_stop = nepal_ai.stop_local_ai_server()
            self.assertFalse(ok_start)
            self.assertIn("Remote tunnel", msg_start)
            self.assertFalse(ok_stop)
            self.assertIn("Remote tunnel", msg_stop)

    def test_two_pass_reclassification_audits_already_classified_items(self):
        import nepal_news_scheduler

        with (
            patch("nepal_ai.is_gpu_idle_for_background", return_value=True),
            patch("nepal_news_store.query_supabase") as mock_sql,
            patch("nepal_ai.reclassify_uncategorized_story") as mock_reclass,
            patch("nepal_news_scheduler._invalidate_store_caches_after_sync"),
        ):
            # Pass 1 returns [], Pass 2 returns 1 already-classified article, then UPDATE returns []
            mock_sql.side_effect = [
                [],
                [
                    {
                        "canonical_id": "cid_classified_1",
                        "title": "Kathmandu and New Delhi sign power transit agreement",
                        "headline_english": "Kathmandu and New Delhi sign power transit agreement",
                        "summary": "Officials signed a cross-border electricity transmission deal.",
                        "source": "Setopati",
                        "link": "https://setopati.com/2",
                        "primary_section": "Nepal Internal",
                    }
                ],
                [],
            ]
            mock_reclass.return_value = {"ok": True, "category": "India in Nepal", "reason": "Bilateral India-Nepal deal"}
            changed = nepal_news_scheduler.run_ai_low_confidence_reclassification_sweep(batch_size=5)
            self.assertEqual(changed, 1)
            self.assertEqual(mock_reclass.call_count, 1)
            update_sql = mock_sql.call_args_list[2][0][0]
            self.assertIn("India in Nepal", update_sql)

    def test_auto_tunnel_url_discovery_mode(self):
        import os

        with (
            patch.dict(os.environ, {"LOCAL_AI_BASE_URL": "auto", "LOCAL_AI_API_KEY": ""}, clear=False),
            patch("nepal_ai._get_published_tunnel_info", return_value=("https://ai.gkshah.com.np/v1", "synced_key_xyz")),
        ):
            self.assertEqual(nepal_ai._get_local_ai_base_url(), "https://ai.gkshah.com.np/v1")
            self.assertTrue(nepal_ai.is_local_ai_remote())
            self.assertEqual(nepal_ai._get_local_ai_api_key(), "synced_key_xyz")
            self.assertEqual(nepal_ai._ai_request_headers(), {"Authorization": "Bearer synced_key_xyz"})

    def test_geopolitical_analytics_snapshot_and_multiformat_reports(self):
        import datetime
        import nepal_analytics

        now_dt = datetime.datetime.now(datetime.timezone.utc)
        bundle = {
            "nepali": [
                {
                    "title": "नेपाल र भारतबीच जलविद्युत व्यापार सम्झौतामा हस्ताक्षर",
                    "headline_english": "Nepal and India sign hydropower trade agreement",
                    "summary": "Officials welcomed the cross-border electricity transmission partnership.",
                    "primary_section": "India in Nepal",
                    "source": "Setopati",
                    "published_dt": now_dt,
                    "exact_time": "Today 15:00",
                    "link": "https://setopati.com/hydro",
                },
                {
                    "title": "Kathmandu border protest sparks clash concern",
                    "headline_english": "Kathmandu border protest sparks clash concern",
                    "summary": "Police arrested demonstrators during a border treaty dispute.",
                    "primary_section": "China in Nepal",
                    "source": "The Kathmandu Post",
                    "published_dt": now_dt - datetime.timedelta(hours=1),
                    "exact_time": "Today 14:00",
                    "link": "https://kathmandupost.com/border",
                },
            ],
            "indian": [
                {
                    "title": "New Delhi summit reviews bilateral transit corridor",
                    "headline_english": "New Delhi summit reviews bilateral transit corridor",
                    "summary": "Foreign ministry envoys discussed railway and port transit.",
                    "primary_section": "India in Nepal",
                    "source": "The Hindu",
                    "published_dt": now_dt,
                    "exact_time": "Today 14:45",
                    "link": "https://thehindu.com/nepal",
                }
            ],
            "x": [
                {
                    "text": "Border dispute and blockade tension rising on social feeds",
                    "structured_category": "India in Nepal",
                    "platform": "x",
                    "author_name": "Test Analyst",
                    "handle": "test_analyst",
                    "sentiment": "Alert / Critical",
                    "published_dt": now_dt,
                    "exact_time": "Today 15:10",
                    "link": "https://x.com/test_analyst/status/1",
                },
                {
                    "text": "UN delegation welcomed new investment grant for Nepal",
                    "structured_category": "Nepal-External",
                    "platform": "facebook",
                    "author_name": "Diplomacy Watch",
                    "handle": "dipwatch",
                    "sentiment": "Positive",
                    "published_dt": now_dt,
                    "exact_time": "Today 15:05",
                    "link": "https://facebook.com/dipwatch/1",
                },
            ],
        }

        snap = nepal_analytics.build_analytics_snapshot(bundle)
        self.assertEqual(snap["total_count"], 5)
        self.assertEqual(snap["geo_count"], 5)
        self.assertEqual(snap["india_count"], 3)
        self.assertEqual(snap["china_count"], 1)
        self.assertEqual(snap["external_count"], 1)
        self.assertIn("Energy & Hydropower", snap["theme_counts"])
        self.assertIn("Border & Sovereignty", snap["theme_counts"])

        # Custom report generation (deterministic fallback for restricted user + multi-format exports)
        with patch("auth_store.get_user_ai_config", return_value={"user_id": 9, "ai_enabled": False}):
            rep = nepal_ai.generate_custom_intelligence_report(
                items=snap["records"],
                report_title="Nepal Geopolitical Test Report",
                template_name="Executive Geopolitical Brief",
                custom_instructions="Focus on hydropower and border issues.",
                metrics_summary=nepal_analytics.format_metrics_summary_for_prompt(snap, snap["records"]),
                timeframe_label="12h",
                user={"id": 9, "username": "viewer9", "role": "user"},
            )
            self.assertTrue(rep["ok"])
            self.assertFalse(rep["ai_powered"])
            self.assertIn("Nepal Geopolitical Test Report", rep["report_markdown"])

        docx_bytes = nepal_analytics.export_report_docx(
            "Nepal Geopolitical Test Report", rep["report_markdown"], "12h", rep["engine_label"], snap, snap["records"]
        )
        self.assertTrue(docx_bytes.startswith(b"PK"))
        html_out = nepal_analytics.export_report_html(
            "Nepal Geopolitical Test Report", rep["report_markdown"], "12h", rep["engine_label"], snap, snap["records"]
        )
        self.assertIn("<!DOCTYPE html>", html_out)
        csv_out = nepal_analytics.export_report_csv(snap["records"])
        self.assertIn("India in Nepal", csv_out)
        txt_out = nepal_analytics.export_report_txt(
            "Nepal Geopolitical Test Report", rep["report_markdown"], "12h", rep["engine_label"]
        )
        self.assertIn("NEPAL GEOPOLITICAL TEST REPORT", txt_out)

    def test_cloudflare_workers_ai_tier2_fallback_when_local_gpu_offline(self):
        import os

        with (
            patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "cf_acct_123", "CLOUDFLARE_AI_API_TOKEN": "cf_tok_123"}),
            patch("nepal_ai.is_ai_circuit_open", return_value=True),
            patch("nepal_ai.httpx.Client") as mock_client,
        ):
            mock_resp = mock_client.return_value.__enter__.return_value.post.return_value
            mock_resp.raise_for_status.return_value = None
            mock_resp.json.return_value = {
                "choices": [{"message": {"content": "Cloudflare Workers AI fallback response."}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 10},
            }
            res = nepal_ai._call_local_chat_completion(
                [{"role": "user", "content": "Summarize"}],
                interactive=True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["engine_label"], "Cloudflare Workers AI (Free)")
            self.assertIn("Cloudflare Workers AI fallback response.", res["text"])


if __name__ == "__main__":
    unittest.main()
