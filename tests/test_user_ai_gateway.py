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

    def test_stream_cf_qa_answer_streams_sse_deltas_with_think_suppression(self):
        import os
        from unittest import mock

        sse_lines = [
            'data: {"choices": [{"delta": {"content": "<think>internal reasoning"}}]}',
            "",
            'data: {"choices": [{"delta": {"content": "should not appear"}}]}',
            'data: {"choices": [{"delta": {"content": "</think>Nepal budget talks"}}]}',
            'data: {"choices": [{"delta": {"content": "Nepal budget talks"}}]}',
            'data: {"choices": [{"delta": {"content": " advanced today."}}]}',
            "data: [DONE]",
        ]

        with (
            patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "acct", "CLOUDFLARE_AI_API_TOKEN": "tok"}),
            patch("nepal_ai.httpx.Client") as mock_client,
            patch("nepal_ai._log_ai_usage"),
        ):
            mock_resp = mock_client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value
            mock_resp.status_code = 200
            mock_resp.iter_lines.return_value = sse_lines
            meta: dict = {}
            status: dict = {}
            set_meta_calls: list = []

            def _set_meta(lbl, ok=True):
                set_meta_calls.append((lbl, ok))
                meta["ok"] = ok
                meta["engine_label"] = lbl

            chunks = list(
                nepal_ai._stream_cf_qa_answer(
                    [{"role": "user", "content": "What happened?"}],
                    max_tokens=560,
                    user={"id": 0, "username": "admin", "role": "admin"},
                    set_meta=_set_meta,
                    status=status,
                    badge_reason="while Local GPU is offline",
                )
            )
            joined = "".join(chunks)
            self.assertIn("Nepal budget talks advanced today.", joined)
            self.assertNotIn("should not appear", joined)
            self.assertIn("Cloudflare Workers AI", joined)
            self.assertIn("while Local GPU is offline", joined)
            self.assertTrue(status.get("ok"))
            self.assertTrue(meta.get("ok"))
            self.assertEqual(set_meta_calls[0][0], meta["engine_label"])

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
            self.assertTrue(res["engine_label"].startswith("Cloudflare Workers AI"))
            self.assertEqual(nepal_ai.detect_engine_tier(res["engine_label"]), 2)
            self.assertIn("Cloudflare Workers AI fallback response.", res["text"])

    def test_four_class_sentiment_negative_preserved_by_ai_verifier(self):
        ai_user = {"id": 11, "username": "analyst11", "role": "admin"}
        with (
            patch("auth_store.get_user_ai_config", return_value={"user_id": 11, "ai_enabled": True, "calls_24h": 0}),
            patch("nepal_ai._call_local_chat_completion") as mock_llm,
            patch("nepal_ai._save_cached_response"),
            patch("nepal_ai._log_ai_usage"),
        ):
            mock_llm.return_value = {
                "ok": True,
                "text": '{"sentiment": "Negative", "is_sarcasm_or_rhetoric": false, "reason": "Harsh partisan criticism without an active security alert."}',
                "prompt_tokens": 90,
                "completion_tokens": 22,
                "latency_ms": 210,
                "engine_label": "Gemma 3 4B · Local GPU",
            }
            out = nepal_ai.verify_social_alert_sentiment(
                text="Another failed policy announcement that hurts small borrowers.",
                author_name="Civic Watch",
                current_sentiment="Alert / Critical",
                item_id="senti_neg_1",
                user=ai_user,
            )
            self.assertTrue(out["ok"])
            self.assertEqual(out["sentiment"], "Negative")

    def test_proper_noun_normalization_and_per_chunk_mt_fallback(self):
        ai_user = {"id": 12, "username": "reader12", "role": "user"}
        long_paras = [
            ("रवि लामिछाने र वालेन्द्र शाहबीच सिंहदरबारमा भेटवार्ता भएको छ। " * 18).strip(),
            ("अर्थ मन्त्रालयले नया आर्थिक प्याकेज सार्वजनिक गरेको छ। " * 18).strip(),
        ]
        with (
            patch("auth_store.get_user_ai_config", return_value={"user_id": 12, "ai_enabled": True, "allow_briefs": True, "calls_24h": 0}),
            patch("nepal_ai._call_local_chat_completion") as mock_llm,
            patch("nepal_ai._save_cached_response"),
            patch("nepal_ai._log_ai_usage"),
            patch("nepal_summarizer._translate_batch_to_en_with_meta", return_value=(["Finance Ministry unveiled a new economic package."], "google")) as mock_mt,
        ):
            mock_llm.side_effect = [
                {"ok": True, "text": "Walendra Shah meets officials in Singhadarbar", "prompt_tokens": 30, "completion_tokens": 10, "latency_ms": 150, "engine_label": "Gemma 3 4B · Local GPU"},
                {"ok": True, "text": "Rabi Lamichhane and Walendra Shah held talks in Singhadarbar.", "prompt_tokens": 180, "completion_tokens": 25, "latency_ms": 250, "engine_label": "Gemma 3 4B · Local GPU"},
                {"ok": False, "error": "timeout"},
            ]
            tr = nepal_ai.translate_article_chunked_ai(
                raw_title="वालेन्द्र शाहको सिंहदरबार भेटवार्ता",
                paragraphs=long_paras,
                source_lang="ne",
                item_id="chunk_fb_1",
                user=ai_user,
            )
            self.assertTrue(tr["ok"])
            self.assertIn("Balendra Shah", tr["translated_title"])
            self.assertIn("Singha Durbar", tr["translated_text"])
            self.assertIn("Finance Ministry unveiled a new economic package.", tr["translated_text"])
            self.assertIn("MT Fallback", tr["engine_label"])
            self.assertEqual(mock_mt.call_count, 1)

    def test_tier2_cloudflare_attribution_preserved_in_cache_and_usage_log(self):
        ai_user = {"id": 13, "username": "editor13", "role": "user"}
        with (
            patch("auth_store.get_user_ai_config", return_value={"user_id": 13, "ai_enabled": True, "allow_briefs": True, "calls_24h": 0}),
            patch("nepal_ai._call_local_chat_completion") as mock_llm,
            patch("nepal_ai._save_cached_response") as mock_save,
            patch("nepal_ai._log_ai_usage") as mock_log,
        ):
            mock_llm.return_value = {
                "ok": True,
                "text": '{"headline_english": "Nepal and India review border trade", "brief": "Officials from Nepal and India reviewed customs infrastructure at Birgunj. Both sides agreed to expand digital clearance."}',
                "prompt_tokens": 100,
                "completion_tokens": 32,
                "latency_ms": 340,
                "engine_label": "Cloudflare Workers AI (Free)",
                "tier": "cloudflare_ai",
            }
            res = nepal_ai.generate_ai_news_brief(
                raw_title="नेपाल र भारतबीच व्यापार समीक्षा",
                source_text="वीरगन्ज भन्सारमा नेपाल र भारतका अधिकारीबीच बैठक सम्पन्न भएको छ।",
                source_name="Setopati",
                item_id="cf_attr_1",
                user=ai_user,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["engine_label"], "Cloudflare Workers AI (Free)")
            saved_payload = mock_save.call_args.kwargs["payload"]
            self.assertEqual(saved_payload["engine_label"], "Cloudflare Workers AI (Free)")
            self.assertEqual(mock_log.call_args.kwargs["model_name"], "Cloudflare Workers AI (Free)")

    def test_remote_502_trips_cb_immediately_and_qa_streams_cloudflare_fallback(self):
        import httpx
        import os

        admin_user = {"id": 0, "username": "admin", "role": "admin"}
        req = httpx.Request("POST", "https://ai.gkshah.com.np/v1/chat/completions")
        resp_502 = httpx.Response(502, request=req)
        http_err = httpx.HTTPStatusError("Bad Gateway", request=req, response=resp_502)

        with (
            patch.dict(os.environ, {"LOCAL_AI_BASE_URL": "https://ai.gkshah.com.np/v1", "CLOUDFLARE_ACCOUNT_ID": "acct", "CLOUDFLARE_AI_API_TOKEN": "tok"}),
            patch("nepal_ai.httpx.Client") as mock_client,
            patch("nepal_ai._stream_cf_qa_answer") as mock_cf,
            patch("nepal_ai._log_ai_usage"),
        ):
            def _fake_cf_stream(messages, max_tokens=560, temperature=0.2, user=None, feature="qa", set_meta=None, status=None, badge_reason=""):
                if set_meta is not None:
                    set_meta("Cloudflare Workers AI (Free)", ok=True)
                if status is not None:
                    status["ok"] = True
                yield "CF Q&A answer."
                yield "\n\n*(Answered via **Tier 2 · Cloudflare Workers AI (Free)** while Local GPU is offline.)*"
            mock_cf.side_effect = _fake_cf_stream
            mock_stream_cm = mock_client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value
            mock_stream_cm.raise_for_status.side_effect = http_err
            chunks = list(
                nepal_ai.stream_ask_the_monitor(
                    question="What happened?",
                    context_items=[{"title": "Nepal budget review", "source": "Setopati", "category": "Economy"}],
                    user=admin_user,
                )
            )
            joined = "".join(chunks)
            self.assertIn("CF Q&A answer.", joined)
            self.assertIn("Cloudflare Workers AI", joined)
            self.assertTrue(nepal_ai.is_ai_circuit_open())
            self.assertEqual(mock_cf.call_count, 1)

    def test_bilingual_export_grouping_and_stage2_related_ai_fallback(self):
        import datetime
        import app as nepal_app
        import nepal_summarizer as summ

        now_dt = datetime.datetime(2026, 12, 8, 12, 0, tzinfo=datetime.timezone.utc)
        export_items = [
            {
                "title": "नेपाल र भारतबीच ४० मेगावाट विद्युत् व्यापार सम्झौतामा हस्ताक्षर",
                "source_label": "eKantipur",
                "published_dt": now_dt,
                "link": "https://ekantipur.com/news/power-40mw",
                "raw_item": {"title": "नेपाल र भारतबीच ४० मेगावाट विद्युत् व्यापार सम्झौतामा हस्ताक्षर", "summary": "४० मेगावाट बिजुली निर्यात सम्झौता।"},
            },
            {
                "title": "Nepal and India sign 40 MW electricity trade agreement",
                "source_label": "The Kathmandu Post",
                "published_dt": now_dt - datetime.timedelta(hours=2),
                "link": "https://kathmandupost.com/money/power-40mw",
                "raw_item": {"title": "Nepal and India sign 40 MW electricity trade agreement", "summary": "40 MW power export agreement signed."},
            },
        ]
        grouped = nepal_app._group_related_export_items(export_items)
        self.assertEqual(len(grouped), 2)
        self.assertFalse(grouped[0]["is_related_child"])
        self.assertTrue(grouped[1]["is_related_child"])
        self.assertEqual(grouped[1]["parent_link"], "https://ekantipur.com/news/power-40mw")

        # Stage-2 AI verify fallback returns deterministic matches when AI is unavailable
        target = {
            "canonical_id": "rel_t_1",
            "source": "eKantipur",
            "title": "नेपाल र भारतबीच ४० मेगावाट विद्युत् व्यापार सम्झौता",
            "summary": "विद्युत् व्यापार सम्झौता सम्पन्न।",
            "link": "https://ekantipur.com/1",
            "language": "Nepali",
            "published_dt": now_dt,
        }
        cands = [
            {
                "canonical_id": "rel_c_1",
                "source": "The Kathmandu Post",
                "title": "Nepal and India sign 40 MW electricity trade deal",
                "summary": "40 MW electricity trade agreement signed.",
                "link": "https://kathmandupost.com/1",
                "language": "English",
                "published_dt": now_dt,
            },
            {
                "canonical_id": "rel_c_2",
                "source": "MyRepublica",
                "title": "40 MW Nepal-India electricity trade pact signed",
                "summary": "Electricity trade deal between Nepal and India.",
                "link": "https://myrepublica.nagariknetwork.com/1",
                "language": "English",
                "published_dt": now_dt,
            },
        ]
        with (
            patch("nepal_ai.check_user_ai_access", return_value={"allowed": True}),
            patch("nepal_ai.verify_related_articles_with_ai", return_value={"ok": False, "fallback": True}),
        ):
            rel = summ.find_comprehensive_related_articles(
                target,
                candidates=cands,
                user={"id": 1, "username": "admin", "role": "admin"},
                enable_ai_verify=True,
            )
            self.assertEqual(len(rel), 2)

    def test_honest_tier_badges_and_qa_out_meta(self):
        import os

        self.assertEqual(nepal_ai.detect_engine_tier("Gemma 3 4B · Local GPU"), 1)
        self.assertEqual(nepal_ai.detect_engine_tier("Cloudflare Workers AI (Free)"), 2)
        self.assertEqual(nepal_ai.detect_engine_tier("IndicTrans2"), 2)
        self.assertEqual(nepal_ai.detect_engine_tier("LexRank Extractive"), 3)

        self.assertEqual(
            nepal_ai.format_honest_tier_badge("Gemma 3 4B · Local GPU (Cached)"),
            "Tier 1 · Gemma 3 4B · Local GPU (Cached)",
        )
        self.assertEqual(
            nepal_ai.format_honest_tier_badge("Gemma 3 4B · Local GPU + MT Fallback"),
            "Tier 1+2 · Gemma 3 4B · Local GPU + MT Fallback",
        )
        self.assertEqual(
            nepal_ai.format_honest_tier_badge("Cloudflare Workers AI (Free)"),
            "Tier 2 · Cloudflare Workers AI (Free)",
        )
        self.assertEqual(
            nepal_ai.format_honest_tier_badge("Google Translate + LexRank"),
            "Tier 2+3 · Google Translate + LexRank",
        )
        self.assertEqual(
            nepal_ai.format_honest_tier_badge("", default_tier3_label="LexRank Extractive"),
            "Tier 3 · LexRank Extractive",
        )

        # Native English brief keeps translation_engine="" while reporting Tier 3 LexRank badge
        en_sample = {
            "canonical_id": "honest_en_1",
            "title": "Nepal Rastra Bank reviews liquidity facility",
            "summary": "Nepal Rastra Bank reviewed overnight liquidity windows for commercial banks on Wednesday.",
            "full_content": "Nepal Rastra Bank reviewed overnight liquidity windows for commercial banks on Wednesday.",
            "source": "The Kathmandu Post",
            "language": "English",
            "link": "https://kathmandupost.com/money/2026/12/09/nrb-liquidity",
        }
        with (
            patch("nepal_fetcher.extract_article_full_text", return_value=""),
            patch("nepal_news_store.hydrate_article_full_content"),
            patch("nepal_summarizer.find_comprehensive_related_articles", return_value=[]),
        ):
            en_brief = generate_on_demand_news_brief(en_sample, user=None)
        self.assertTrue(en_brief["ok"])
        self.assertEqual(en_brief["translation_engine"], "")
        self.assertEqual(en_brief["tier_badge"], "Tier 3 · LexRank Extractive")

        # stream_ask_the_monitor populates out_meta with exact Tier 2 when circuit is open
        qa_meta = {}
        with (
            patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": "acct", "CLOUDFLARE_AI_API_TOKEN": "tok"}),
            patch("nepal_ai.is_ai_circuit_open", return_value=True),
            patch("nepal_ai._stream_cf_qa_answer") as mock_cf,
            patch("nepal_ai._log_ai_usage"),
        ):
            def _fake_cf_stream(messages, max_tokens=560, temperature=0.2, user=None, feature="qa", set_meta=None, status=None, badge_reason=""):
                if set_meta is not None:
                    set_meta("Cloudflare Workers AI (Free)", ok=True)
                if status is not None:
                    status["ok"] = True
                yield "CF summary."
                yield "\n\n*(Answered via **Tier 2 · Cloudflare Workers AI (Free)** while Local GPU is offline.)*"
            mock_cf.side_effect = _fake_cf_stream
            _ = list(
                nepal_ai.stream_ask_the_monitor(
                    question="Summarize",
                    context_items=[{"title": "Budget bill", "source": "Setopati", "category": "Economy"}],
                    user={"id": 0, "username": "admin", "role": "admin"},
                    out_meta=qa_meta,
                )
            )
        self.assertTrue(qa_meta.get("ok"))
        self.assertEqual(qa_meta.get("tier_number"), 2)
        self.assertEqual(qa_meta.get("tier_badge"), "Tier 2 · Cloudflare Workers AI (Free)")

    def test_gemma4_and_cloudflare_model_attribution_and_think_stripping(self):
        import nepal_summarizer as summ

        # Ensure Cloudflare containing 'Gemma 4' still maps cleanly to Tier 2, not Tier 1
        self.assertEqual(nepal_ai.detect_engine_tier("Gemma 4 E2B · Local GPU"), 1)
        self.assertEqual(nepal_ai.detect_engine_tier("Cloudflare Workers AI (Gemma 4 26B)"), 2)
        self.assertEqual(nepal_ai.detect_engine_tier("Cloudflare Workers AI (Qwen3 30B)"), 2)
        self.assertEqual(
            nepal_ai.format_honest_tier_badge("Gemma 4 E2B · Local GPU"),
            "Tier 1 · Gemma 4 E2B · Local GPU",
        )
        self.assertEqual(
            nepal_ai.format_honest_tier_badge("Cloudflare Workers AI (Gemma 4 26B)"),
            "Tier 2 · Cloudflare Workers AI (Gemma 4 26B)",
        )

        # Verify hidden thinking blocks are stripped
        self.assertEqual(
            nepal_ai._strip_thinking_blocks("<think>internal notes</think>\nFinal Answer"),
            "Final Answer",
        )
        self.assertEqual(
            nepal_ai._strip_thinking_blocks("<|think|>step 1\nstep 2<|/think|>{\"ok\": true}"),
            "{\"ok\": true}",
        )

        # Single-chunk translate folds headline + body into ONE GPU call instead of two
        ai_user = {"id": 15, "username": "reader15", "role": "admin"}
        with (
            patch("auth_store.get_user_ai_config", return_value={"user_id": 15, "ai_enabled": True, "allow_briefs": True, "calls_24h": 0}),
            patch("nepal_ai._call_local_chat_completion") as mock_llm,
            patch("nepal_ai._save_cached_response"),
            patch("nepal_ai._log_ai_usage"),
        ):
            mock_llm.return_value = {
                "ok": True,
                "text": '{"headline": "Nepal reviews hydro tariff", "body": "Officials reviewed cross-border electricity tariffs on Tuesday."}',
                "prompt_tokens": 110,
                "completion_tokens": 28,
                "latency_ms": 180,
                "engine_label": "Gemma 4 E2B · Local GPU",
            }
            tr_one = nepal_ai.translate_article_chunked_ai(
                raw_title="नेपालले जलविद्युत् महसुल समीक्षा गर्यो",
                paragraphs=["अधिकारीहरूले मंगलबार अन्तरदेशीय विद्युत् महसुल समीक्षा गरेका छन्।"],
                source_lang="ne",
                item_id="single_chunk_1",
                user=ai_user,
            )
            self.assertTrue(tr_one["ok"])
            self.assertEqual(mock_llm.call_count, 1)
            self.assertIn("hydro tariff", tr_one["translated_title"].lower())

        # Cached bilingual feature extraction returns isolated mutable sets identically on repeat calls
        tf1, af1, bg1, nm1 = summ._extract_unified_bilingual_features(
            "नेपाल-भारत व्यापार सम्झौता",
            "काठमाडौंमा ४० मेगावाट सम्झौता सम्पन्न।",
            "Nepal-India trade agreement",
        )
        tf2, af2, bg2, nm2 = summ._extract_unified_bilingual_features(
            "नेपाल-भारत व्यापार सम्झौता",
            "काठमाडौंमा ४० मेगावाट सम्झौता सम्पन्न।",
            "Nepal-India trade agreement",
        )
        self.assertEqual((tf1, af1, bg1, nm1), (tf2, af2, bg2, nm2))
        tf1.add("__mutated__")
        self.assertNotIn("__mutated__", tf2)


if __name__ == "__main__":
    unittest.main()
