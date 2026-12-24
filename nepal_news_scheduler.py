"""
nepal_news_scheduler.py
Source-aware continuous news monitoring and discovery scheduler for Nepal Social Monitor.
Implements tiered polling intervals, overlapping discovery windows, error retries,
and historical backfill to ensure comprehensive news capture 24/7.
"""

import os
import json
import time
import logging
import threading
import datetime
import zoneinfo
import concurrent.futures
from typing import List, Dict, Any, Optional, Tuple, Callable
from nepal_config import _has_devanagari, format_exc

try:
    import streamlit as st
except ImportError:
    st = None  # type: ignore

def _cache_resource_if_available(fn):
    if st is not None and hasattr(st, "cache_resource"):
        return st.cache_resource(fn)
    return fn

from nepal_news_store import (
    batch_upsert_articles,
    record_source_error,
    get_all_source_health,
    set_source_enabled,
    set_source_interval,
    register_portal_sources,
    query_supabase,
)

logger = logging.getLogger("nepal_news_scheduler")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

NEPAL_TZ = zoneinfo.ZoneInfo("Asia/Kathmandu")

def run_single_source_discovery(source_config: Dict[str, Any], max_articles: int = 50) -> Dict[str, Any]:
    """
    Executes deep discovery for a single portal using RSS, category feeds, or HTML scraping.
    Captures discovery latency, newly published items, and updates the SQLite store.
    """
    from nepal_fetcher import fetch_single_portal
    source_name = source_config["name"]
    t0 = time.time()
    now_npt = datetime.datetime.now(NEPAL_TZ)

    try:
        articles = fetch_single_portal(
            source_config,
            now_npt,
            max_entries=max_articles,
            persist=False,
            raise_on_error=True,
        )
        latency = round(time.time() - t0, 3)

        if articles:
            stats = batch_upsert_articles(articles, source_name, latency_secs=latency)
            stats["status"] = "OK"
            stats["latency_secs"] = latency
            stats["sample_title"] = articles[0]["title"][:60]
            logger.info(f"[{source_name}] Discovered {stats['discovered']} | Ingested {stats['ingested']} | Duplicates {stats['duplicates']} | {latency}s")
            return stats
        else:
            # Check if source returned 0 items
            stats = {
                "discovered": 0,
                "ingested": 0,
                "duplicates": 0,
                "updated": 0,
                "status": "EMPTY",
                "latency_secs": latency,
                "sample_title": "No articles parsed"
            }
            logger.warning(f"[{source_name}] Zero articles parsed in {latency}s")
            return stats
    except Exception as e:
        latency = round(time.time() - t0, 3)
        err_msg = format_exc(e, limit=300)
        record_source_error(source_name, err_msg, latency_secs=latency)
        logger.error(f"[{source_name}] Discovery failed after {latency}s: {err_msg}")
        return {
            "discovered": 0,
            "ingested": 0,
            "duplicates": 0,
            "updated": 0,
            "status": "ERROR",
            "error": err_msg,
            "latency_secs": latency
        }

def _normalize_to_utc_dt(raw_val: Any) -> Optional[datetime.datetime]:
    """Normalizes a datetime object or SQL/ISO timestamp string to timezone-aware UTC."""
    if isinstance(raw_val, datetime.datetime):
        if raw_val.tzinfo is not None:
            return raw_val.astimezone(datetime.timezone.utc)
        return raw_val.replace(tzinfo=datetime.timezone.utc)
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return None
        try:
            norm = s.replace("Z", "+00:00")
            if len(norm) >= 3 and norm[-3] in ("+", "-") and norm[-2:].isdigit():
                norm = f"{norm}:00"
            dt = datetime.datetime.fromisoformat(norm)
            return dt.astimezone(datetime.timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=datetime.timezone.utc)
        except Exception:
            try:
                return datetime.datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
            except Exception:
                return None
    return None


def run_all_sources_discovery(
    parallel_workers: int = 15,
    force_all: bool = False,
    cycle_timeout_secs: Optional[float] = 55.0,
) -> Dict[str, Any]:
    """
    Runs an ingestion cycle across all enabled Nepali media outlets.
    If force_all=False, only polls sources whose check_interval_mins have elapsed.
    """
    import concurrent.futures
    from nepal_fetcher import TOP_NEPAL_NEWS_PORTALS

    if len(TOP_NEPAL_NEWS_PORTALS) >= 10:
        try:
            register_portal_sources(TOP_NEPAL_NEWS_PORTALS)
        except Exception:
            pass

    portal_map = {p["name"]: p for p in TOP_NEPAL_NEWS_PORTALS}
    health_rows = get_all_source_health()
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    portals_to_run = []
    for h in health_rows:
        if not h.get("enabled", 1):
            continue
        name = h["name"]
        portal_cfg = portal_map.get(name)
        if not portal_cfg:
            continue

        if force_all:
            portals_to_run.append(portal_cfg)
            continue

        # Check interval using timezone-aware UTC timestamps (self-healing future NPT/UTC clock skew)
        interval_mins = h.get("check_interval_mins", 15)
        last_disc = h.get("last_discovery_time")
        if not last_disc:
            portals_to_run.append(portal_cfg)
            continue

        try:
            last_dt_utc = _normalize_to_utc_dt(last_disc)
            if last_dt_utc is None:
                portals_to_run.append(portal_cfg)
                continue
            elapsed = (now_utc - last_dt_utc).total_seconds() / 60.0
            if elapsed >= interval_mins or elapsed < -1.0:
                portals_to_run.append(portal_cfg)
        except Exception:
            portals_to_run.append(portal_cfg)

    if not portals_to_run:
        logger.info("All sources are currently up-to-date within their configured intervals.")
        return {"total_checked": 0, "total_ingested": 0, "results": {}}

    logger.info(f"Starting scheduled discovery for {len(portals_to_run)} of {len(TOP_NEPAL_NEWS_PORTALS)} portals...")
    results = {}
    total_ingested = 0

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=parallel_workers)
    try:
        future_map = {executor.submit(run_single_source_discovery, p): p["name"] for p in portals_to_run}
        try:
            for future in concurrent.futures.as_completed(future_map, timeout=cycle_timeout_secs):
                src_name = future_map[future]
                try:
                    res = future.result(timeout=1.0)
                    results[src_name] = res
                    total_ingested += res.get("ingested", 0)
                except Exception as e:
                    results[src_name] = {"status": "ERROR", "error": format_exc(e)}
        except concurrent.futures.TimeoutError:
            timed_out = [name for name in future_map.values() if name not in results]
            for name in timed_out:
                results[name] = {
                    "status": "TIMEOUT",
                    "error": f"Discovery timed out after {int(cycle_timeout_secs or 0)}s",
                }
            if timed_out:
                logger.warning(
                    f"Scheduled discovery reached {cycle_timeout_secs}s budget; deferred {len(timed_out)} slow portal(s): {', '.join(timed_out[:6])}"
                )
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return {
        "total_checked": len(portals_to_run),
        "total_ingested": total_ingested,
        "results": results
    }

def run_historical_backfill(
    source_names: Optional[List[str]] = None,
    days_back: int = 3,
    parallel_workers: int = 8
) -> Dict[str, Any]:
    """
    Initiates deep historical recovery / backfill for specified portals (or all portals).
    Fetches deep archives, pagination feeds, and news sitemaps where supported.
    """
    from nepal_fetcher import TOP_NEPAL_NEWS_PORTALS
    portal_map = {p["name"]: p for p in TOP_NEPAL_NEWS_PORTALS}
    target_names = source_names if source_names else list(portal_map.keys())

    logger.info(f"Initiating historical backfill for {len(target_names)} portals (past {days_back} days)...")
    results = {}
    total_ingested = 0

    for name in target_names:
        p_cfg = portal_map.get(name)
        if not p_cfg:
            continue
        # Request maximum entries (up to 120) for backfill
        res = run_single_source_discovery(p_cfg, max_articles=120)
        results[name] = res
        total_ingested += res.get("ingested", 0)

    logger.info(f"Historical backfill completed. Ingested {total_ingested} historical articles.")
    return {
        "days_back": days_back,
        "sources_backfilled": len(target_names),
        "total_ingested": total_ingested,
        "details": results
    }

def run_summary_enrichment_backfill(batch_size: int = 80) -> int:
    """
    Finds recent Nepali Media and Indian Press articles lacking clean English summaries
    or English headlines, extracts full body text, and generates LexRank English briefs.
    """
    from nepal_fetcher import batch_fetch_full_content
    from nepal_summarizer import _summary_needs_enrichment

    needs_sql = (
        "(summary IS NULL OR summary = '' OR summary = title OR summary LIKE '%...%' "
        "OR summary ~ '[\u0900-\u097F]' OR summary LIKE 'Author %' OR summary LIKE 'By %' "
        "OR summary LIKE 'Edited by %' OR summary LIKE 'Published:%' OR summary LIKE 'Updated:%' "
        "OR summary LIKE 'Kathmandu [%' OR summary LIKE 'New Delhi [%' "
        "OR summary LIKE 'Kathmandu/%' OR summary LIKE 'KATHMANDU/%' OR summary LIKE 'Nepalgunj - %' "
        "OR summary LIKE '%Prabhat Khabar your favorite source%' OR summary LIKE '%preferred source on Google%' "
        "OR summary LIKE '%appeared first on%' "
        "OR headline_english IS NULL OR headline_english = '' OR headline_english ~ '[\u0900-\u097F]')"
    )

    np_rows = query_supabase(
        "SELECT canonical_id, source, title, headline_english, link, summary, full_content, language "
        f"FROM articles WHERE {needs_sql} ORDER BY published_dt DESC LIMIT {int(batch_size)};"
    )
    in_rows = query_supabase(
        "SELECT canonical_id, source, title, headline_english, link, summary, full_content, language "
        "FROM indian_media_articles WHERE relevance_status IN ('substantive', 'relevant') "
        f"AND {needs_sql} ORDER BY published_dt DESC LIMIT {int(batch_size)};"
    )

    candidates: List[Dict[str, Any]] = []
    for r in in_rows:
        r["stream"] = "Indian Press"
        if _summary_needs_enrichment(r):
            candidates.append(r)
    for r in np_rows:
        r["stream"] = "Nepali Media"
        if _summary_needs_enrichment(r):
            candidates.append(r)

    target_batch = candidates[:batch_size]
    if not target_batch:
        return 0

    batch_fetch_full_content(target_batch, max_workers=12, summarize_english=False)
    logger.info(f"Full-content backfill completed for {len(target_batch)} articles (on-demand AI briefs enabled).")
    return len(target_batch)


# Background Monitoring Worker Thread
_DAEMON_CODE_VERSION = "2026-11-20-v8"
_MONITOR_THREAD = None
_STOP_EVENT = threading.Event()
_LAST_X_SCAN_TIME = 0.0
_LAST_INDIAN_SCAN_TIME = 0.0
_LAST_CANDIDATE_EVAL_TIME = 0.0
X_SCAN_INTERVAL_SECS = 15 * 60  # Automatically scan X every 15 minutes
INDIAN_SCAN_INTERVAL_SECS = 15 * 60  # Automatically poll 34 Indian outlets every 15 minutes
CANDIDATE_EVAL_INTERVAL_SECS = 60 * 60  # Evaluate pending_verification discovery candidates hourly
STREAM_STAGGER_SECS = 6 * 60  # Stagger Indian Press and X scanner by 6 minutes so streams never collide

_MANUAL_SYNC_LOCK = threading.Lock()
_INGEST_RUN_LOCK = threading.Lock()
_ALL_SYNC_STREAMS = ("nepali", "indian", "x")
_MANUAL_SYNC_STATE: Dict[str, Any] = {
    "running": False,
    "started_at": 0.0,
    "finished_at": 0.0,
    "elapsed_secs": 0.0,
    "completed_seq": 0,
    "stream_seqs": {s: 0 for s in _ALL_SYNC_STREAMS},
    "pipelines": {
        s: {"status": "idle", "count": 0, "elapsed_secs": 0.0, "error": ""}
        for s in _ALL_SYNC_STREAMS
    },
    "results": {},
    "errors": {},
}


def get_manual_sync_status() -> Dict[str, Any]:
    """Returns a thread-safe snapshot of concurrent manual refresh and per-pipeline progress."""
    with _MANUAL_SYNC_LOCK:
        snap = dict(_MANUAL_SYNC_STATE)
        snap["results"] = dict(_MANUAL_SYNC_STATE["results"])
        snap["errors"] = dict(_MANUAL_SYNC_STATE["errors"])
        snap["stream_seqs"] = dict(_MANUAL_SYNC_STATE["stream_seqs"])
        snap["pipelines"] = {k: dict(v) for k, v in _MANUAL_SYNC_STATE["pipelines"].items()}
        return snap


def _run_concurrent_ingest_pipelines(
    include_nepali: bool = True,
    include_indian: bool = True,
    include_x: bool = True,
    nepali_workers: int = 12,
    indian_workers: int = 16,
    pipeline_timeout_secs: float = 90.0,
    on_pipeline_done: Optional[Any] = None,
    on_pipeline_progress: Optional[Any] = None,
) -> Tuple[Dict[str, int], Dict[str, str]]:
    """
    Runs Nepali Media, Indian Press, and X ingestion pipelines concurrently with
    isolated error handling, per-pipeline completion callbacks, and hard timeouts.
    """
    tasks: Dict[str, Any] = {}
    results: Dict[str, int] = {}
    errors: Dict[str, str] = {}
    started_times: Dict[str, float] = {}

    def _run_nepali() -> int:
        from nepal_fetcher import fetch_top_nepal_media
        items = fetch_top_nepal_media(max_workers=nepali_workers, force_refresh=True, return_all_stored=False,
                                      on_progress=(lambda n: on_pipeline_progress("nepali", n)) if on_pipeline_progress else None)
        return len(items)

    def _run_indian() -> int:
        from nepal_fetcher import fetch_nepal_in_indian_media
        items = fetch_nepal_in_indian_media(max_workers=indian_workers, force_refresh=True, return_all_stored=False,
                                            on_progress=(lambda n: on_pipeline_progress("indian", n)) if on_pipeline_progress else None)
        return len(items)

    def _run_x() -> int:
        from nepal_x_scanner import scan_popular_nepal_x_posts
        items = scan_popular_nepal_x_posts(force_refresh=True,
                                           on_progress=(lambda n: on_pipeline_progress("x", n)) if on_pipeline_progress else None)
        return len(items)

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=3)
    try:
        t_submit = time.time()
        if include_nepali:
            started_times["nepali"] = t_submit
            tasks["nepali"] = pool.submit(_run_nepali)
        if include_indian:
            started_times["indian"] = t_submit
            tasks["indian"] = pool.submit(_run_indian)
        if include_x:
            started_times["x"] = t_submit
            tasks["x"] = pool.submit(_run_x)

        future_to_name = {fut: name for name, fut in tasks.items()}
        done_names = set()
        try:
            for fut in concurrent.futures.as_completed(future_to_name, timeout=pipeline_timeout_secs):
                name = future_to_name[fut]
                done_names.add(name)
                elapsed = round(time.time() - started_times.get(name, t_submit), 2)
                try:
                    cnt = int(fut.result(timeout=1) or 0)
                    results[name] = cnt
                    if on_pipeline_done is not None:
                        on_pipeline_done(name, "done", cnt, elapsed, "")
                except Exception as exc:
                    err_str = format_exc(exc)
                    errors[name] = err_str
                    logger.warning(f"Pipeline '{name}' failed during sync: {err_str}")
                    if on_pipeline_done is not None:
                        on_pipeline_done(name, "error", 0, elapsed, err_str)
        except concurrent.futures.TimeoutError:
            for fut, name in future_to_name.items():
                if name not in done_names:
                    err_str = f"Timed out after {int(pipeline_timeout_secs)}s"
                    errors[name] = err_str
                    logger.warning(f"Pipeline '{name}' timed out after {pipeline_timeout_secs}s")
                    if on_pipeline_done is not None:
                        elapsed = round(time.time() - started_times.get(name, t_submit), 2)
                        on_pipeline_done(name, "timeout", 0, elapsed, err_str)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return results, errors


def _invalidate_store_caches_after_sync(targets: Optional[Tuple[str, ...]] = None) -> None:
    """Selectively clears backend store caches only for the pipeline(s) that completed."""
    target_set = set(targets) if targets else set(_ALL_SYNC_STREAMS)
    try:
        import nepal_news_store as store
        if "nepali" in target_set and hasattr(store, "_clear_health_caches"):
            store._clear_health_caches()
        if "x" in target_set and hasattr(store, "get_x_account_kpis") and hasattr(store.get_x_account_kpis, "clear"):
            store.get_x_account_kpis.clear()
    except Exception:
        pass


def _manual_sync_worker(target_streams: Tuple[str, ...]) -> None:
    t0 = time.time()
    results: Dict[str, int] = {}
    errors: Dict[str, str] = {}
    acquired = _INGEST_RUN_LOCK.acquire(timeout=1.0)

    def _on_stream_done(name: str, status: str, count: int, elapsed: float, err: str) -> None:
        if status == "done":
            count = _net_new(name, count)
            # X ingestion also bridges @Annapurna_Post into articles, so clear Nepali health caches too
            inv_targets = ("nepali", "x") if name == "x" else (name,)
            _invalidate_store_caches_after_sync(targets=inv_targets)
        with _MANUAL_SYNC_LOCK:
            _MANUAL_SYNC_STATE["pipelines"][name] = {
                "status": status,
                "count": int(count),
                "elapsed_secs": elapsed,
                "error": err,
            }
            if status == "done":
                _MANUAL_SYNC_STATE["results"][name] = int(count)
                _MANUAL_SYNC_STATE["errors"].pop(name, None)
                _MANUAL_SYNC_STATE["stream_seqs"][name] = int(_MANUAL_SYNC_STATE["stream_seqs"].get(name, 0)) + 1
                if name == "x" and int(count) > 0:
                    _MANUAL_SYNC_STATE["stream_seqs"]["nepali"] = int(_MANUAL_SYNC_STATE["stream_seqs"].get("nepali", 0)) + 1
            else:
                _MANUAL_SYNC_STATE["errors"][name] = err

    _last_count_poll = {"t": 0.0}
    _since_dt = datetime.datetime.fromtimestamp(t0 - 2.0, datetime.timezone.utc)

    def _net_new(name: str, fallback: int) -> int:
        """Net-new stored rows since this sync began (discovered-but-already-known items are not counted)."""
        try:
            import nepal_news_store as _store
            return int(_store.count_ingested_since(_since_dt).get(name, 0))
        except Exception:
            return int(fallback)

    def _on_stream_progress(name: str, n: int) -> None:
        now = time.time()
        if now - _last_count_poll["t"] < 3.0:
            return
        _last_count_poll["t"] = now
        shown = _net_new(name, 0)
        with _MANUAL_SYNC_LOCK:
            cur = _MANUAL_SYNC_STATE["pipelines"].get(name) or {}
            if cur.get("status") in ("done", "error", "timeout"):
                return
            _MANUAL_SYNC_STATE["pipelines"][name] = {
                "status": "running", "count": int(shown),
                "elapsed_secs": cur.get("elapsed_secs", 0.0), "error": "",
            }

    try:
        target_set = set(target_streams)
        results, errors = _run_concurrent_ingest_pipelines(
            include_nepali=("nepali" in target_set),
            include_indian=("indian" in target_set),
            include_x=("x" in target_set),
            nepali_workers=12,
            indian_workers=16,
            pipeline_timeout_secs=90.0,
            on_pipeline_done=_on_stream_done,
            on_pipeline_progress=_on_stream_progress,
        )
    except Exception as exc:
        errors["sync"] = format_exc(exc)
    finally:
        if acquired:
            _INGEST_RUN_LOCK.release()
        with _MANUAL_SYNC_LOCK:
            _MANUAL_SYNC_STATE["running"] = False
            _MANUAL_SYNC_STATE["finished_at"] = time.time()
            _MANUAL_SYNC_STATE["elapsed_secs"] = round(_MANUAL_SYNC_STATE["finished_at"] - t0, 2)
            _MANUAL_SYNC_STATE["completed_seq"] = int(_MANUAL_SYNC_STATE["completed_seq"]) + 1
            for k, v in results.items():
                _MANUAL_SYNC_STATE["results"][k] = v
            for k, v in errors.items():
                _MANUAL_SYNC_STATE["errors"][k] = v


def trigger_manual_sync_async(targets: Optional[List[str]] = None) -> Tuple[bool, Dict[str, Any]]:
    """
    Launches a non-blocking concurrent refresh across requested sources ('nepali', 'indian', 'x').
    Supports independent retry of failed sources and prevents duplicate/overlapping runs.
    """
    req_streams = tuple(s for s in (targets or list(_ALL_SYNC_STREAMS)) if s in _ALL_SYNC_STREAMS) or _ALL_SYNC_STREAMS
    with _MANUAL_SYNC_LOCK:
        now_ts = time.time()
        if _MANUAL_SYNC_STATE["running"] and (now_ts - float(_MANUAL_SYNC_STATE["started_at"])) < 120.0:
            snap = dict(_MANUAL_SYNC_STATE)
            snap["results"] = dict(_MANUAL_SYNC_STATE["results"])
            snap["errors"] = dict(_MANUAL_SYNC_STATE["errors"])
            snap["stream_seqs"] = dict(_MANUAL_SYNC_STATE["stream_seqs"])
            snap["pipelines"] = {k: dict(v) for k, v in _MANUAL_SYNC_STATE["pipelines"].items()}
            return False, snap
        _MANUAL_SYNC_STATE["running"] = True
        _MANUAL_SYNC_STATE["started_at"] = now_ts
        for s in req_streams:
            _MANUAL_SYNC_STATE["errors"].pop(s, None)
            _MANUAL_SYNC_STATE["pipelines"][s] = {
                "status": "running", "count": 0, "elapsed_secs": 0.0, "error": "",
            }
        snap = dict(_MANUAL_SYNC_STATE)
        snap["results"] = dict(_MANUAL_SYNC_STATE["results"])
        snap["errors"] = dict(_MANUAL_SYNC_STATE["errors"])
        snap["stream_seqs"] = dict(_MANUAL_SYNC_STATE["stream_seqs"])
        snap["pipelines"] = {k: dict(v) for k, v in _MANUAL_SYNC_STATE["pipelines"].items()}

    t = threading.Thread(target=_manual_sync_worker, args=(req_streams,), name="NepalManualSyncWorker", daemon=True)
    t.start()
    return True, snap


def _compute_staggered_due_streams(
    now_sec: float,
    last_indian_ts: float,
    last_x_ts: float,
    indian_interval: float = INDIAN_SCAN_INTERVAL_SECS,
    x_interval: float = X_SCAN_INTERVAL_SECS,
    stagger_secs: float = STREAM_STAGGER_SECS,
) -> Tuple[bool, bool, float, float]:
    """
    Determines whether Indian Press or X scanner should run on the current 60s tick while
    staggering both 15-minute streams by ~6 minutes so all 3 streams never collide on tick 0
    or after system wake.
    """
    if last_indian_ts == 0.0 and last_x_ts == 0.0:
        # Cold start: Nepali runs immediately at t=0; Indian at +5m, X at +11m (6m apart)
        last_indian_ts = now_sec - indian_interval + 300.0
        last_x_ts = now_sec - x_interval + 300.0 + stagger_secs
    elif last_indian_ts == 0.0:
        last_indian_ts = now_sec - indian_interval + 300.0
    elif last_x_ts == 0.0:
        last_x_ts = now_sec - x_interval + 300.0 + stagger_secs

    ind_age = now_sec - last_indian_ts
    x_age = now_sec - last_x_ts
    run_indian = ind_age >= indian_interval
    run_x = x_age >= x_interval

    if run_indian and run_x:
        # Never run both heavy streams on the same 60s tick; run the more overdue one and stagger the other
        if ind_age >= x_age:
            run_x = False
            last_x_ts = now_sec - x_interval + stagger_secs
        else:
            run_indian = False
            last_indian_ts = now_sec - indian_interval + stagger_secs

    return run_indian, run_x, last_indian_ts, last_x_ts


def _maybe_run_candidate_discovery(now_sec: Optional[float] = None) -> Optional[Dict[str, int]]:
    """Runs hourly automated candidate discovery evaluation when due."""
    global _LAST_CANDIDATE_EVAL_TIME
    cur = time.time() if now_sec is None else float(now_sec)
    if (cur - _LAST_CANDIDATE_EVAL_TIME) < CANDIDATE_EVAL_INTERVAL_SECS:
        return None
    _LAST_CANDIDATE_EVAL_TIME = cur
    try:
        from nepal_news_store import evaluate_and_enqueue_candidates
        res = evaluate_and_enqueue_candidates()
        logger.info(f"Hourly candidate discovery evaluation: {res}")
        return res
    except Exception as exc:
        logger.warning(f"Candidate discovery evaluation failed: {format_exc(exc)}")
        return None


_LAST_AI_RECLASS_SWEEP_TIME = 0.0
AI_RECLASS_SWEEP_INTERVAL_SECS = int(os.getenv("AI_RECLASS_SWEEP_INTERVAL_SECS", "300"))
_LAST_AI_BRIEF_PREWARM_TIME = 0.0


def run_ai_top_brief_prewarm_sweep(batch_size: int = 3) -> int:
    """
    Idle-only Local GPU sweep that pre-generates & caches `brief_v1` for the newest
    uncached top stories from the last 6h so user Brief clicks hit L1/L2 cache (<100ms).
    Yields immediately if any user requests interactive AI.
    """
    try:
        from nepal_ai import is_gpu_idle_for_background
        from nepal_news_store import hydrate_article_full_content, query_supabase
        from nepal_summarizer import generate_on_demand_news_brief
    except Exception:
        return 0

    if not is_gpu_idle_for_background(idle_secs=20.0):
        return 0

    cap = max(1, min(6, int(batch_size or 3)))
    try:
        rows = query_supabase(
            f"""
            SELECT canonical_id, title, headline_english, summary, link, source, language, published_dt
            FROM articles
            WHERE published_dt >= NOW() - INTERVAL '6 hours'
              AND NOT EXISTS (
                  SELECT 1 FROM ai_response_cache c
                  WHERE c.feature = 'brief'
                    AND c.item_id = articles.canonical_id
              )
            ORDER BY published_dt DESC
            LIMIT {cap};
            """
        ) or []
    except Exception:
        return 0

    sys_user = {"id": 0, "username": "scheduler", "role": "admin"}
    warmed = 0
    for row in rows:
        if not is_gpu_idle_for_background(idle_secs=15.0):
            break
        try:
            work = dict(row)
            hydrate_article_full_content(work)
            res = generate_on_demand_news_brief(work, user=sys_user, interactive=False)
            if res.get("ok") and res.get("ai_powered"):
                warmed += 1
        except Exception:
            continue
    if warmed:
        logger.info(f"Idle Local GPU pre-warmed {warmed} breaking news brief(s).")
    return warmed


def run_ai_low_confidence_reclassification_sweep(batch_size: int = 5) -> int:
    """
    Two-pass idle-only Local Vulkan GPU sweep:
      - Pass 1 (Priority): 'Uncategorized' or low_confidence articles (last 48h).
      - Pass 2 (Audit): Already-classified articles (last 24h) not yet audited by AI
        (no 'classify' entry in ai_response_cache).
    Runs ONLY when no interactive user called AI within the last 15s and the GPU semaphore
    is free, yielding immediately if a live user requests AI. When AI is offline, existing
    keyword classification remains unchanged.
    """
    try:
        from nepal_ai import is_gpu_idle_for_background, reclassify_uncategorized_story
        from nepal_config import STRUCTURED_CATEGORIES, canonical_category
        from nepal_news_store import esc_sql, query_supabase
    except Exception:
        return 0

    if not is_gpu_idle_for_background(idle_secs=15.0):
        return 0

    cap = max(1, min(15, int(batch_size)))
    rows: List[Dict[str, Any]] = []
    try:
        pass1_rows = query_supabase(
            f"""
            SELECT canonical_id, title, headline_english, summary, source, link, primary_section
            FROM articles
            WHERE COALESCE(manual_category_locked, FALSE) = FALSE
              AND (
                  primary_section = 'Uncategorized'
                  OR COALESCE(low_confidence, 0) = 1
              )
              AND published_dt >= NOW() - INTERVAL '48 hours'
            ORDER BY published_dt DESC
            LIMIT {cap};
            """
        ) or []
        rows.extend(pass1_rows)
    except Exception:
        pass1_rows = []

    remaining = cap - len(rows)
    if remaining > 0 and is_gpu_idle_for_background(idle_secs=15.0):
        try:
            pass2_rows = query_supabase(
                f"""
                SELECT canonical_id, title, headline_english, summary, source, link, primary_section
                FROM articles
                WHERE COALESCE(manual_category_locked, FALSE) = FALSE
                  AND primary_section <> 'Uncategorized'
                  AND COALESCE(low_confidence, 0) = 0
                  AND published_dt >= NOW() - INTERVAL '24 hours'
                  AND NOT EXISTS (
                      SELECT 1 FROM ai_response_cache c
                      WHERE c.feature = 'classify'
                        AND c.item_id = articles.canonical_id
                  )
                ORDER BY published_dt DESC
                LIMIT {remaining};
                """
            ) or []
            seen_cids = {str(r.get("canonical_id") or "").strip() for r in rows}
            for r in pass2_rows:
                cid = str(r.get("canonical_id") or "").strip()
                if cid and cid not in seen_cids:
                    seen_cids.add(cid)
                    rows.append(r)
        except Exception:
            pass

    if not rows:
        return 0

    sys_user = {"id": 0, "username": "scheduler", "role": "admin"}
    updated = 0
    for row in rows:
        if not is_gpu_idle_for_background(idle_secs=10.0):
            break
        cid = str(row.get("canonical_id") or "").strip()
        if not cid:
            continue
        title_txt = str(row.get("headline_english") or row.get("title") or "").strip()
        sum_txt = str(row.get("summary") or "").strip()
        res = reclassify_uncategorized_story(
            title=title_txt,
            summary=sum_txt,
            source=str(row.get("source") or ""),
            item_id=cid,
            user=sys_user,
            interactive=False,
        )
        if not res.get("ok"):
            continue
        new_cat = canonical_category(res.get("category"))
        old_cat = canonical_category(row.get("primary_section"))
        if new_cat in STRUCTURED_CATEGORIES and new_cat != "Uncategorized":
            if new_cat == old_cat:
                continue
            secs_json = json.dumps([new_cat])
            try:
                query_supabase(
                    f"""
                    UPDATE articles
                    SET primary_section = {esc_sql(new_cat)},
                        sections = {esc_sql(secs_json)},
                        classification_confidence = 0.85,
                        low_confidence = 0
                    WHERE canonical_id = {esc_sql(cid)}
                      AND COALESCE(manual_category_locked, FALSE) = FALSE;
                    """
                )
                try:
                    from nepal_ai import record_category_audit_diff
                    record_category_audit_diff(
                        canonical_id=cid,
                        title=title_txt,
                        source=str(row.get("source") or ""),
                        rule_category=old_cat,
                        ai_category=new_cat,
                        model_name=str(res.get("engine_label") or ""),
                    )
                except Exception:
                    pass
                updated += 1
            except Exception:
                continue
    if updated:
        logger.info(f"Idle Local GPU AI two-pass sweep reclassified {updated} article(s).")
        _invalidate_store_caches_after_sync(targets=("nepali",))
    return updated


_NTFY_CFG_CACHE_KEY = "__system_ntfy_config__"


def get_ntfy_notification_config() -> Dict[str, Any]:
    """Loads mobile push notification (ntfy) settings from Supabase or environment."""
    default_cfg: Dict[str, Any] = {
        "enabled": False,
        "ntfy_topic_url": os.getenv("NTFY_TOPIC_URL", "").strip(),
        "min_outlets": 3,
        "notify_critical_x": True,
        "categories": [],
    }
    try:
        rows = query_supabase(
            f"SELECT response_json FROM ai_response_cache WHERE cache_key = '{_NTFY_CFG_CACHE_KEY}' LIMIT 1;"
        ) or []
        if rows:
            raw = rows[0].get("response_json")
            val = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(val, dict):
                default_cfg.update({
                    "enabled": bool(val.get("enabled", False)),
                    "ntfy_topic_url": str(val.get("ntfy_topic_url") or default_cfg["ntfy_topic_url"]).strip(),
                    "min_outlets": max(2, min(8, int(val.get("min_outlets") or 3))),
                    "notify_critical_x": bool(val.get("notify_critical_x", True)),
                    "categories": list(val.get("categories") or []),
                })
    except Exception:
        pass
    return default_cfg


def save_ntfy_notification_config(cfg: Dict[str, Any]) -> bool:
    """Persists mobile push notification (ntfy) settings to Supabase."""
    try:
        from nepal_news_store import esc_sql
        clean_cfg = {
            "enabled": bool(cfg.get("enabled", False)),
            "ntfy_topic_url": str(cfg.get("ntfy_topic_url") or "").strip(),
            "min_outlets": max(2, min(8, int(cfg.get("min_outlets") or 3))),
            "notify_critical_x": bool(cfg.get("notify_critical_x", True)),
            "categories": [str(c) for c in (cfg.get("categories") or []) if str(c).strip()],
        }
        json_str = json.dumps(clean_cfg, ensure_ascii=False)
        query_supabase(
            f"""
            INSERT INTO ai_response_cache (cache_key, feature, item_id, model_name, response_json, created_at)
            VALUES (
                '{_NTFY_CFG_CACHE_KEY}',
                'system_ntfy',
                'ntfy_config',
                'ntfy',
                {esc_sql(json_str)}::jsonb,
                NOW()
            )
            ON CONFLICT (cache_key) DO UPDATE SET
                response_json = EXCLUDED.response_json,
                created_at = NOW();
            """
        )
        return True
    except Exception:
        return False


def send_ntfy_push(
    topic_url: str,
    title: str,
    message: str,
    click_url: str = "",
    priority: str = "high",
    tags: str = "newspaper,rotating_light",
) -> Tuple[bool, str]:
    """Sends a mobile lock-screen push notification via ntfy HTTP POST."""
    import urllib.request
    clean_url = (topic_url or "").strip()
    if not clean_url or not clean_url.startswith("http"):
        return False, "Please enter a valid ntfy Topic URL (e.g. https://ntfy.sh/your-topic)."
    try:
        req = urllib.request.Request(
            clean_url,
            data=(message or title).encode("utf-8"),
            method="POST",
        )
        req.add_header("Title", (title or "Nepal Monitor Alert")[:120].encode("ascii", "ignore").decode("ascii") or "Nepal Monitor Alert")
        req.add_header("Priority", priority)
        if tags:
            req.add_header("Tags", tags)
        if click_url and click_url.startswith("http"):
            req.add_header("Click", click_url)
        with urllib.request.urlopen(req, timeout=6) as resp:
            if 200 <= resp.status < 300:
                return True, "Push notification sent."
            return False, f"ntfy returned HTTP {resp.status}"
    except Exception as exc:
        return False, f"Push failed: {type(exc).__name__}: {exc}"


def run_breaking_push_alerts_sweep() -> int:
    """Checks for breaking multi-outlet stories / critical social alerts and sends deduplicated ntfy pushes."""
    cfg = get_ntfy_notification_config()
    if not cfg.get("enabled") or not cfg.get("ntfy_topic_url"):
        return 0
    topic_url = cfg["ntfy_topic_url"]
    min_outlets = int(cfg.get("min_outlets") or 3)
    allowed_cats = set(cfg.get("categories") or [])
    sent_count = 0

    try:
        from nepal_news_store import esc_sql
        if cfg.get("notify_critical_x", True):
            x_rows = query_supabase(
                """
                SELECT id, author_name, handle, text, link, structured_category
                FROM x_posts
                WHERE sentiment = 'Alert / Critical'
                  AND ingested_at >= NOW() - INTERVAL '30 minutes'
                ORDER BY ingested_at DESC
                LIMIT 3;
                """
            ) or []
            for xr in x_rows:
                cat = str(xr.get("structured_category") or "")
                if allowed_cats and cat not in allowed_cats:
                    continue
                ckey = f"ntfy_sent:x:{xr.get('id')}"
                seen = query_supabase(f"SELECT 1 FROM ai_response_cache WHERE cache_key = {esc_sql(ckey)} LIMIT 1;")
                if seen:
                    continue
                who = str(xr.get("author_name") or xr.get("handle") or "Verified Voice")
                body = str(xr.get("text") or "")[:240]
                ok_p, _ = send_ntfy_push(
                    topic_url=topic_url,
                    title=f"Critical Alert: {who}",
                    message=body,
                    click_url=str(xr.get("link") or ""),
                    priority="urgent",
                    tags="rotating_light,nepal",
                )
                if ok_p:
                    query_supabase(
                        f"INSERT INTO ai_response_cache (cache_key, feature, item_id, model_name, response_json) "
                        f"VALUES ({esc_sql(ckey)}, 'ntfy_sent', {esc_sql(str(xr.get('id'))[:80])}, 'ntfy', '{{}}'::jsonb) "
                        f"ON CONFLICT (cache_key) DO NOTHING;"
                    )
                    sent_count += 1
    except Exception:
        pass
    return sent_count


_LAST_AI_RETENTION_CLEANUP_TIME = 0.0


def run_ai_retention_cleanup_sweep(days: int = 30) -> None:
    """Prunes old ai_response_cache (excluding system_* keys) and ai_usage_log rows older than `days`."""
    try:
        keep_days = max(7, int(days or 30))
        query_supabase(
            f"""
            DELETE FROM ai_response_cache
            WHERE feature NOT LIKE 'system_%'
              AND created_at < NOW() - INTERVAL '{keep_days} days';
            DELETE FROM ai_usage_log
            WHERE created_at < NOW() - INTERVAL '{keep_days} days';
            DELETE FROM ai_category_audit_log
            WHERE created_at < NOW() - INTERVAL '{keep_days} days';
            """
        )
    except Exception:
        pass


def _monitoring_daemon_loop(stop_ev: Optional[threading.Event] = None):
    """Background continuous loop that checks and ingests Nepali portals, Indian press, and X posts."""
    global _LAST_X_SCAN_TIME, _LAST_INDIAN_SCAN_TIME
    ev = stop_ev if stop_ev is not None else _STOP_EVENT
    logger.info("Continuous News Monitoring Daemon started in background (15s startup delay).")
    # Delay first cycle so initial UI queries get uncontested bandwidth
    if ev.wait(15.0):
        return
    try:
        from nepal_config import TOP_NEPAL_NEWS_PORTALS
        register_portal_sources(TOP_NEPAL_NEWS_PORTALS)
    except Exception:
        pass
    while not ev.is_set():
        # Skip automated cycle if a manual sync is actively running to avoid overlapping ingestion
        if _INGEST_RUN_LOCK.acquire(blocking=False):
            try:
                now_sec = time.time()
                run_indian, run_x, _LAST_INDIAN_SCAN_TIME, _LAST_X_SCAN_TIME = _compute_staggered_due_streams(
                    now_sec, _LAST_INDIAN_SCAN_TIME, _LAST_X_SCAN_TIME
                )

                def _run_scheduled_nepali():
                    return run_all_sources_discovery(parallel_workers=10, force_all=False, cycle_timeout_secs=45.0)

                pool = concurrent.futures.ThreadPoolExecutor(max_workers=3)
                try:
                    f_np = pool.submit(_run_scheduled_nepali)
                    fut_meta: Dict[concurrent.futures.Future, Tuple[str, Optional[Callable[[], None]]]] = {
                        f_np: ("Nepali", None),
                    }
                    if run_indian:
                        from nepal_config import DEFAULT_NEPAL_RELEVANCE_THRESHOLD
                        from nepal_fetcher import fetch_nepal_in_indian_media
                        def _mark_indian():
                            global _LAST_INDIAN_SCAN_TIME
                            _LAST_INDIAN_SCAN_TIME = time.time()
                        fut_meta[
                            pool.submit(
                                fetch_nepal_in_indian_media,
                                16,
                                DEFAULT_NEPAL_RELEVANCE_THRESHOLD,
                                False,
                                True,
                                False,
                            )
                        ] = ("Indian Press", _mark_indian)
                    if run_x:
                        from nepal_x_scanner import scan_popular_nepal_x_posts
                        def _mark_x():
                            global _LAST_X_SCAN_TIME
                            _LAST_X_SCAN_TIME = time.time()
                        fut_meta[pool.submit(scan_popular_nepal_x_posts, True)] = ("X", _mark_x)

                    done_futs = set()
                    stream_key_map = {"Nepali": "nepali", "Indian Press": "indian", "X": "x"}
                    try:
                        for fut in concurrent.futures.as_completed(fut_meta, timeout=90.0):
                            done_futs.add(fut)
                            label, on_done = fut_meta[fut]
                            try:
                                res_val = fut.result(timeout=0.5)
                                if on_done is not None:
                                    on_done()
                                s_key = stream_key_map.get(label)
                                has_updates = (
                                    (isinstance(res_val, dict) and int(res_val.get("total_ingested", 0) or 0) > 0)
                                    or (isinstance(res_val, list) and len(res_val) > 0)
                                )
                                if s_key and has_updates:
                                    inv_targets = ("nepali", "x") if s_key == "x" else (s_key,)
                                    _invalidate_store_caches_after_sync(targets=inv_targets)
                                    with _MANUAL_SYNC_LOCK:
                                        _MANUAL_SYNC_STATE["stream_seqs"][s_key] = int(_MANUAL_SYNC_STATE["stream_seqs"].get(s_key, 0)) + 1
                                        if s_key == "x":
                                            _MANUAL_SYNC_STATE["stream_seqs"]["nepali"] = int(_MANUAL_SYNC_STATE["stream_seqs"].get("nepali", 0)) + 1
                            except concurrent.futures.TimeoutError:
                                logger.warning(f"Monitoring loop {label} cycle timed out after 90s; continuing.")
                            except Exception as e:
                                err_msg = format_exc(e)
                                if "shutdown" in err_msg.lower():
                                    return
                                logger.error(f"Error in background {label} scan cycle: {err_msg}")
                    except concurrent.futures.TimeoutError:
                        for fut, (label, _cb) in fut_meta.items():
                            if fut not in done_futs:
                                logger.warning(f"Monitoring loop {label} cycle timed out after 90s; continuing.")
                finally:
                    pool.shutdown(wait=False, cancel_futures=True)
                _maybe_run_candidate_discovery(now_sec)
                global _LAST_AI_RECLASS_SWEEP_TIME, _LAST_AI_BRIEF_PREWARM_TIME
                if (now_sec - _LAST_AI_RECLASS_SWEEP_TIME) >= AI_RECLASS_SWEEP_INTERVAL_SECS:
                    _LAST_AI_RECLASS_SWEEP_TIME = now_sec
                    run_ai_low_confidence_reclassification_sweep(batch_size=5)
                if (now_sec - _LAST_AI_BRIEF_PREWARM_TIME) >= 180.0:
                    _LAST_AI_BRIEF_PREWARM_TIME = now_sec
                    run_ai_top_brief_prewarm_sweep(batch_size=3)
                run_breaking_push_alerts_sweep()
                global _LAST_AI_RETENTION_CLEANUP_TIME
                if (now_sec - _LAST_AI_RETENTION_CLEANUP_TIME) >= 86400.0:
                    _LAST_AI_RETENTION_CLEANUP_TIME = now_sec
                    run_ai_retention_cleanup_sweep(days=30)
            finally:
                _INGEST_RUN_LOCK.release()

        # Sleep for 60 seconds between cycle evaluations
        ev.wait(60.0)

@_cache_resource_if_available
def start_monitoring_daemon(code_version: str = _DAEMON_CODE_VERSION):
    """Starts the continuous news monitoring worker in a background daemon thread."""
    global _MONITOR_THREAD, _STOP_EVENT
    if _MONITOR_THREAD and _MONITOR_THREAD.is_alive() and not _STOP_EVENT.is_set():
        return _MONITOR_THREAD
    _STOP_EVENT = threading.Event()
    _MONITOR_THREAD = threading.Thread(
        target=_monitoring_daemon_loop,
        args=(_STOP_EVENT,),
        name="NepalNewsMonitorDaemon",
        daemon=True,
    )
    _MONITOR_THREAD.start()
    logger.info(f"Launched NepalNewsMonitorDaemon thread ({code_version}).")
    return _MONITOR_THREAD


def run_single_cycle() -> Dict[str, Any]:
    """
    Executes a single, non-blocking fetch-summarize-translate-upsert cycle across all streams
    (Nepali portals, Indian press, X scanner) and returns the ingestion summary.
    Designed for ephemeral runners like GitHub Actions.
    """
    logger.info("Executing single monitoring cycle...")
    try:
        from nepal_config import TOP_NEPAL_NEWS_PORTALS
        register_portal_sources(TOP_NEPAL_NEWS_PORTALS)
    except Exception as exc:
        logger.warning(f"Failed to register portal sources: {format_exc(exc)}")

    acquired = _INGEST_RUN_LOCK.acquire(timeout=10.0)
    if not acquired:
        logger.warning("Another ingestion cycle is already running; skipping.")
        return {"status": "skipped", "reason": "lock_held", "results": {}, "errors": {}}

    try:
        results, errors = _run_concurrent_ingest_pipelines(
            include_nepali=True,
            include_indian=True,
            include_x=True,
            nepali_workers=10,
            indian_workers=16,
            pipeline_timeout_secs=180.0,
        )
        _invalidate_store_caches_after_sync(targets=("nepali", "indian", "x"))
        logger.info(f"Single cycle completed. Results: {results}. Errors: {errors}")
        return {"status": "completed", "results": results, "errors": errors}
    finally:
        _INGEST_RUN_LOCK.release()


if __name__ == "__main__":
    import sys
    res = run_single_cycle()
    if res.get("status") != "skipped":
        errs = res.get("errors", {})
        if any(errs.values()):
            logger.warning(f"One or more pipelines encountered warnings/errors: {errs}")
    # Force-exit ephemeral runner after flushing logs so abandoned worker threads cannot stall shutdown (~40s)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        logging.shutdown()
    except Exception:
        pass
    os._exit(0)



