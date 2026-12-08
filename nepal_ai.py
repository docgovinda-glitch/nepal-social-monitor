"""
nepal_ai.py
Per-user gated Local Vulkan LLM Gateway (llama.cpp / OpenAI-compatible HTTP endpoint)
designed for an 8 GB RAM + 8 GB AMD Radeon Pro 580X Intel Mac serving 4-5 concurrent users.

Features:
  1. Strict per-user permission & 24h request cap enforcement via `user_ai_configs`.
  2. Bounded concurrency semaphore (2 parallel slots) so 4-5 concurrent users queue smoothly without VRAM OOM.
  3. Two-tier (L1 memory + L2 Supabase `ai_response_cache`) caching keyed by item hash (0 GPU load on repeat clicks).
  4. Fast circuit breaker & automatic fallback signalling so LexRank / rule-based NLP takes over seamlessly if offline.
  5. Lifecycle helpers to check health, start, or stop the local Vulkan `llama-server` from Admin Settings.
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
from typing import Any, Dict, Generator, List, Optional, Tuple

import httpx

from nepal_config import _has_devanagari

logger = logging.getLogger("nepal_ai")

LOCAL_AI_ROOT = os.path.expanduser(os.getenv("LOCAL_AI_ROOT", "~/.local/llama-vulkan"))
LOCAL_AI_BIN = os.path.expanduser(
    os.getenv("LOCAL_AI_BIN", os.path.join(LOCAL_AI_ROOT, "build", "bin", "llama-server"))
)
LOCAL_AI_MODEL_PATH = os.path.expanduser(
    os.getenv(
        "LOCAL_AI_MODEL_PATH",
        os.path.join(LOCAL_AI_ROOT, "models", "google_gemma-3-4b-it-Q4_K_M.gguf"),
    )
)
LOCAL_AI_PORT = int(os.getenv("LOCAL_AI_PORT", "8081"))
LOCAL_AI_BASE_URL = os.getenv("LOCAL_AI_BASE_URL", f"http://127.0.0.1:{LOCAL_AI_PORT}/v1").rstrip("/")
LOCAL_AI_HEALTH_URL = LOCAL_AI_BASE_URL[:-3] + "/health" if LOCAL_AI_BASE_URL.endswith("/v1") else f"{LOCAL_AI_BASE_URL}/health"
LOCAL_AI_MODEL_LABEL = os.getenv("LOCAL_AI_MODEL_LABEL", "Gemma 3 4B · Local GPU")
LOCAL_AI_MAX_CONCURRENCY = max(1, int(os.getenv("LOCAL_AI_MAX_CONCURRENCY", "2")))
LOCAL_AI_QUEUE_TIMEOUT_SECS = float(os.getenv("LOCAL_AI_QUEUE_TIMEOUT_SECS", "18.0"))
LOCAL_AI_REQUEST_TIMEOUT_SECS = float(os.getenv("LOCAL_AI_REQUEST_TIMEOUT_SECS", "35.0"))


def _get_ai_setting(key: str, default: str = "") -> str:
    """Reads a setting from environment variables first, then Streamlit secrets (for Streamlit Cloud)."""
    val = os.getenv(key)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    try:
        import streamlit as st

        if hasattr(st, "secrets") and key in st.secrets:
            sec_val = str(st.secrets[key]).strip()
            if sec_val:
                return sec_val
    except Exception:
        pass
    return default


_TUNNEL_CACHE_KEY = "__system_tunnel_url__"
_TUNNEL_MEM_LOCK = threading.Lock()
_TUNNEL_MEM_VAL: Tuple[float, str, str] = (0.0, "", "")


def publish_tunnel_url_to_supabase(base_url: str, api_key: str = "") -> bool:
    """Publishes the active Cloudflare Tunnel URL (and encrypted API key) to Supabase so Streamlit Cloud auto-discovers both."""
    clean_url = (base_url or "").strip().rstrip("/")
    if not clean_url:
        return False
    if not clean_url.endswith("/v1"):
        clean_url = f"{clean_url}/v1"
    raw_key = (api_key or _get_ai_setting("LOCAL_AI_API_KEY", "")).strip()
    enc_key = ""
    if raw_key:
        try:
            from auth_store import encrypt_secret
            enc_key = encrypt_secret(raw_key)
        except Exception:
            enc_key = ""
    try:
        payload: Dict[str, Any] = {"base_url": clean_url, "updated_at": time.time()}
        if enc_key:
            payload["enc_api_key"] = enc_key
        _save_cached_response(
            _TUNNEL_CACHE_KEY,
            feature="system_tunnel",
            item_id="local_gpu_tunnel",
            payload=payload,
        )
        with _TUNNEL_MEM_LOCK:
            global _TUNNEL_MEM_VAL
            _TUNNEL_MEM_VAL = (time.time(), clean_url, raw_key)
        return True
    except Exception:
        return False


def _get_published_tunnel_info(ttl_secs: float = 60.0) -> Tuple[str, str]:
    """Fetches (base_url, decrypted_api_key) from Supabase with a 60s in-memory TTL."""
    global _TUNNEL_MEM_VAL
    now = time.time()
    with _TUNNEL_MEM_LOCK:
        ts, cached_url, cached_key = _TUNNEL_MEM_VAL
        if (now - ts) < ttl_secs and cached_url:
            return cached_url, cached_key
    try:
        from nepal_news_store import esc_sql, query_supabase
        rows = query_supabase(
            f"SELECT response_json FROM ai_response_cache WHERE cache_key = {esc_sql(_TUNNEL_CACHE_KEY)} LIMIT 1;"
        )
        if rows:
            raw = rows[0].get("response_json")
            val = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(val, dict) and val.get("base_url"):
                url_str = str(val["base_url"]).strip().rstrip("/")
                dec_key = ""
                if val.get("enc_api_key"):
                    try:
                        from auth_store import decrypt_secret
                        dec_key = decrypt_secret(str(val["enc_api_key"]))
                    except Exception:
                        dec_key = ""
                with _TUNNEL_MEM_LOCK:
                    _TUNNEL_MEM_VAL = (now, url_str, dec_key)
                return url_str, dec_key
    except Exception:
        pass
    return "", ""


def _get_published_tunnel_url(ttl_secs: float = 60.0) -> str:
    """Fetches the latest auto-published tunnel URL from Supabase with a 60s in-memory TTL."""
    return _get_published_tunnel_info(ttl_secs=ttl_secs)[0]


def _get_local_ai_base_url() -> str:
    default_url = f"http://127.0.0.1:{LOCAL_AI_PORT}/v1"
    configured = _get_ai_setting("LOCAL_AI_BASE_URL", "")
    if configured and configured.lower() != "auto":
        return configured.rstrip("/")
    # Auto-discover published tunnel URL when explicitly set to "auto" or running on a remote host (Streamlit Cloud)
    if configured.lower() == "auto" or not os.path.isfile(LOCAL_AI_BIN):
        pub_url = _get_published_tunnel_url()
        if pub_url:
            return pub_url.rstrip("/")
    return default_url.rstrip("/")


def _get_local_ai_health_url() -> str:
    base = _get_local_ai_base_url()
    return base[:-3] + "/health" if base.endswith("/v1") else f"{base}/health"


def _get_local_ai_api_key() -> str:
    direct = _get_ai_setting("LOCAL_AI_API_KEY", "")
    if direct:
        return direct
    if not os.path.isfile(LOCAL_AI_BIN) or _get_ai_setting("LOCAL_AI_BASE_URL", "").lower() == "auto":
        return _get_published_tunnel_info()[1]
    return ""


def _ai_request_headers() -> Dict[str, str]:
    api_key = _get_local_ai_api_key()
    if api_key:
        return {"Authorization": f"Bearer {api_key}"}
    return {}


def _get_cf_ai_config() -> Tuple[str, str, str]:
    """Returns (account_id, api_token, model_id) for Cloudflare Workers AI free-tier fallback."""
    acct = _get_ai_setting("CLOUDFLARE_ACCOUNT_ID", "")
    tok = _get_ai_setting("CLOUDFLARE_AI_API_TOKEN", "")
    model = _get_ai_setting("CLOUDFLARE_AI_MODEL", "@cf/meta/llama-3.1-8b-instruct-fast")
    return acct, tok, model


def _is_cf_ai_configured() -> bool:
    acct, tok, _ = _get_cf_ai_config()
    return bool(acct and tok)


def _call_cf_workers_ai(
    messages: List[Dict[str, str]],
    max_tokens: int = 260,
    temperature: float = 0.15,
) -> Dict[str, Any]:
    """Tier-2 free cloud fallback via Cloudflare Workers AI (OpenAI-compatible endpoint)."""
    acct, tok, model = _get_cf_ai_config()
    if not acct or not tok:
        return {"ok": False, "error": "cf_ai_not_configured"}
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/v1/chat/completions"
    t0 = time.perf_counter()
    try:
        body = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(url, json=body, headers={"Authorization": f"Bearer {tok}"})
            resp.raise_for_status()
            data = resp.json()
        choices = data.get("choices") or []
        text = str(((choices[0].get("message") or {}).get("content") if choices else "") or "").strip()
        usage = data.get("usage") or {}
        if not text:
            return {"ok": False, "error": "cf_empty_response"}
        return {
            "ok": True,
            "text": text,
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "engine_label": "Cloudflare Workers AI (Free)",
        }
    except Exception as exc:
        return {"ok": False, "error": f"cf_{type(exc).__name__}: {exc}"}


def is_local_ai_remote(base_url: Optional[str] = None) -> bool:
    """Returns True when LOCAL_AI_BASE_URL points to a non-localhost tunnel (e.g. Cloudflare Tunnel)."""
    url = (base_url or _get_local_ai_base_url()).lower()
    if not url:
        return False
    return not any(h in url for h in ("127.0.0.1", "localhost", "0.0.0.0", "[::1]"))

_GPU_SEMAPHORE = threading.BoundedSemaphore(LOCAL_AI_MAX_CONCURRENCY)

# Bounded L1 cache in front of Supabase `ai_response_cache` (kept tiny for 8 GB system RAM)
_L1_CACHE_LOCK = threading.Lock()
_L1_CACHE: "collections.OrderedDict[str, Dict[str, Any]]" = collections.OrderedDict()
_L1_CACHE_MAX = 300

# Circuit breaker so feed modals immediately fall back to LexRank when llama-server is off
_CB_LOCK = threading.Lock()
_CB_CONSECUTIVE_FAILS = 0
_CB_OPEN_UNTIL = 0.0
_CB_THRESHOLD = 2
_CB_COOLDOWN_SECS = 20.0
_LAST_INTERACTIVE_AI_TS = 0.0

_PID_FILE = os.path.join(LOCAL_AI_ROOT, "llama-server.pid")
_LOG_FILE = os.path.join(LOCAL_AI_ROOT, "llama-server.log")


def is_ai_circuit_open() -> bool:
    with _CB_LOCK:
        return time.time() < _CB_OPEN_UNTIL


def _record_ai_success() -> None:
    global _CB_CONSECUTIVE_FAILS, _CB_OPEN_UNTIL
    with _CB_LOCK:
        _CB_CONSECUTIVE_FAILS = 0
        _CB_OPEN_UNTIL = 0.0


def _record_ai_failure(reason: str = "") -> None:
    global _CB_CONSECUTIVE_FAILS, _CB_OPEN_UNTIL
    with _CB_LOCK:
        _CB_CONSECUTIVE_FAILS += 1
        if _CB_CONSECUTIVE_FAILS >= _CB_THRESHOLD:
            _CB_OPEN_UNTIL = time.time() + _CB_COOLDOWN_SECS
            logger.info(f"Local AI circuit breaker opened for {_CB_COOLDOWN_SECS}s ({reason})")


def check_local_ai_server_health(timeout: float = 1.5) -> Dict[str, Any]:
    """Probes the local or tunneled Vulkan llama-server health endpoint and verifies local binary/model files."""
    base_url = _get_local_ai_base_url()
    health_url = _get_local_ai_health_url()
    remote = is_local_ai_remote(base_url)
    bin_ready = os.path.isfile(LOCAL_AI_BIN) and os.access(LOCAL_AI_BIN, os.X_OK)
    model_ready = os.path.isfile(LOCAL_AI_MODEL_PATH) and os.path.getsize(LOCAL_AI_MODEL_PATH) > 100_000_000
    info: Dict[str, Any] = {
        "online": False,
        "status": "offline",
        "model": LOCAL_AI_MODEL_LABEL,
        "base_url": base_url,
        "is_remote": remote,
        "auth_configured": bool(_get_local_ai_api_key()),
        "cf_fallback_ready": _is_cf_ai_configured(),
        "binary_ready": bin_ready,
        "model_ready": model_ready,
        "binary_path": LOCAL_AI_BIN,
        "model_path": LOCAL_AI_MODEL_PATH,
    }
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(health_url, headers=_ai_request_headers())
            if resp.status_code == 200:
                payload = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
                st_str = str(payload.get("status") or "ok").lower()
                info["online"] = st_str in ("ok", "healthy")
                info["status"] = "online" if info["online"] else st_str
                if info["online"]:
                    _record_ai_success()
                return info
            if resp.status_code == 503:
                info["status"] = "loading_model"
                return info
    except Exception:
        pass
    return info


def start_local_ai_server_background() -> Tuple[bool, str]:
    """Starts `run_local_ai.sh` as a detached background daemon if not already online."""
    if is_local_ai_remote():
        return False, "Remote tunnel configured (LOCAL_AI_BASE_URL is non-local). Start llama-server on your host machine."
    health = check_local_ai_server_health(timeout=1.2)
    if health["online"]:
        return True, "Local GPU AI server is already online."
    if not health["binary_ready"]:
        return False, f"llama-server binary not found at {LOCAL_AI_BIN}"
    if not health["model_ready"]:
        return False, f"GGUF model not found at {LOCAL_AI_MODEL_PATH}"

    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run_local_ai.sh")
    os.makedirs(LOCAL_AI_ROOT, exist_ok=True)
    log_fh = open(_LOG_FILE, "a", encoding="utf-8")
    env = os.environ.copy()
    env.setdefault("ENABLE_LOCAL_TRANSLATION_FALLBACK", "false")
    api_key = _get_local_ai_api_key()
    if api_key:
        env["LOCAL_AI_API_KEY"] = api_key

    try:
        if os.path.isfile(script_path) and os.access(script_path, os.X_OK):
            cmd = [script_path]
        else:
            vk_sdk = os.path.expanduser("~/.local/vulkan-sdk/macOS")
            env["VULKAN_SDK"] = vk_sdk
            icd = os.path.join(vk_sdk, "share", "vulkan", "icd.d", "MoltenVK_icd.json")
            if os.path.isfile(icd):
                env["VK_ICD_FILENAMES"] = icd
            env["DYLD_LIBRARY_PATH"] = f"{os.path.join(vk_sdk, 'lib')}:{env.get('DYLD_LIBRARY_PATH', '')}"
            cmd = [
                LOCAL_AI_BIN,
                "-m", LOCAL_AI_MODEL_PATH,
                "--host", "127.0.0.1",
                "--port", str(LOCAL_AI_PORT),
                "-ngl", "99",
                "-fa", "off",
                "-c", "4096",
                "-np", str(LOCAL_AI_MAX_CONCURRENCY),
            ]
        proc = subprocess.Popen(
            cmd,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        with open(_PID_FILE, "w", encoding="utf-8") as pf:
            pf.write(str(proc.pid))
    except Exception as exc:
        log_fh.close()
        return False, f"Failed to start local GPU server: {type(exc).__name__}: {exc}"

    # Poll briefly up to 8 seconds for fast Vulkan load
    deadline = time.time() + 8.0
    while time.time() < deadline:
        if proc.poll() is not None:
            return False, f"llama-server exited early (code {proc.returncode}). Check {_LOG_FILE}."
        st_check = check_local_ai_server_health(timeout=1.0)
        if st_check["online"]:
            return True, f"Local Vulkan GPU server started (PID {proc.pid})."
        time.sleep(0.6)
    return True, f"Local Vulkan GPU server is loading model into VRAM (PID {proc.pid})…"


def stop_local_ai_server() -> Tuple[bool, str]:
    """Stops the managed background llama-server process and frees Radeon VRAM."""
    if is_local_ai_remote():
        return False, "Remote tunnel configured. Stop llama-server on your host machine."
    stopped = False
    if os.path.isfile(_PID_FILE):
        try:
            pid = int(open(_PID_FILE, "r", encoding="utf-8").read().strip())
            os.kill(pid, signal.SIGTERM)
            stopped = True
        except Exception:
            pass
        try:
            os.remove(_PID_FILE)
        except Exception:
            pass
    if not stopped:
        try:
            subprocess.run(["pkill", "-f", f"llama-server.*--port {LOCAL_AI_PORT}"], check=False)
        except Exception:
            pass
    time.sleep(0.5)
    if not check_local_ai_server_health(timeout=0.8)["online"]:
        return True, "Local GPU AI server stopped and VRAM released."
    return False, "Server is still shutting down."


def check_user_ai_access(user: Optional[Dict[str, Any]], feature: str = "brief") -> Dict[str, Any]:
    """
    Validates whether `user` has permission and remaining 24-hour quota for `feature`
    ('brief', 'qa', or 'digest').
    """
    if not isinstance(user, dict) or not user.get("username"):
        return {"allowed": False, "reason": "no_user_session", "config": {}}

    uid = int(user.get("id") or 0)
    role = str(user.get("role") or "user").lower()

    # Bootstrap fallback admin (uid == 0 when DB has no custom users yet)
    if uid <= 0:
        if role == "admin":
            cfg = {
                "user_id": 0,
                "ai_enabled": True,
                "daily_request_limit": 0,
                "allow_briefs": True,
                "allow_qa": True,
                "allow_digest": True,
                "calls_24h": 0,
            }
            return {"allowed": True, "reason": "ok", "config": cfg}
        return {"allowed": False, "reason": "ai_disabled_for_user", "config": {}}

    try:
        from auth_store import get_user_ai_config
        cfg = get_user_ai_config(uid, role=role)
    except Exception:
        cfg = {"ai_enabled": role == "admin", "daily_request_limit": 0, "calls_24h": 0}

    if not cfg.get("ai_enabled"):
        return {"allowed": False, "reason": "ai_disabled_for_user", "config": cfg}

    feat_map = {
        "brief": "allow_briefs",
        "social": "allow_briefs",
        "triage": "allow_briefs",
        "classify": "allow_briefs",
        "sentiment": "allow_briefs",
        "qa": "allow_qa",
        "vetting": "allow_qa",
        "digest": "allow_digest",
        "whatsapp_roundup": "allow_digest",
    }
    flag_key = feat_map.get(feature, "allow_briefs")
    if not cfg.get(flag_key, True):
        return {"allowed": False, "reason": f"feature_{feature}_disabled", "config": cfg}

    limit = int(cfg.get("daily_request_limit") or 0)
    used = int(cfg.get("calls_24h") or 0)
    if limit > 0 and used >= limit:
        return {"allowed": False, "reason": "daily_limit_reached", "config": cfg}

    return {"allowed": True, "reason": "ok", "config": cfg}


def _make_cache_key(feature: str, item_id: str, text_fingerprint: str) -> str:
    digest = hashlib.sha256(f"{feature}|{item_id}|{text_fingerprint}".encode("utf-8", errors="ignore")).hexdigest()[:24]
    clean_id = re.sub(r"[^a-zA-Z0-9_:-]", "", (item_id or "")[:40])
    return f"{feature}:{clean_id}:{digest}"


def _get_cached_response(cache_key: str) -> Optional[Dict[str, Any]]:
    with _L1_CACHE_LOCK:
        if cache_key in _L1_CACHE:
            _L1_CACHE.move_to_end(cache_key)
            return dict(_L1_CACHE[cache_key])
    try:
        from nepal_news_store import esc_sql, query_supabase
        rows = query_supabase(
            f"SELECT response_json FROM ai_response_cache WHERE cache_key = {esc_sql(cache_key)} LIMIT 1;"
        )
        if rows:
            raw = rows[0].get("response_json")
            val = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(val, dict):
                with _L1_CACHE_LOCK:
                    _L1_CACHE[cache_key] = dict(val)
                    while len(_L1_CACHE) > _L1_CACHE_MAX:
                        _L1_CACHE.popitem(last=False)
                return dict(val)
    except Exception:
        pass
    return None


def _save_cached_response(cache_key: str, feature: str, item_id: str, payload: Dict[str, Any]) -> None:
    with _L1_CACHE_LOCK:
        _L1_CACHE[cache_key] = dict(payload)
        while len(_L1_CACHE) > _L1_CACHE_MAX:
            _L1_CACHE.popitem(last=False)
    try:
        from nepal_news_store import esc_sql, query_supabase
        json_str = json.dumps(payload, ensure_ascii=False)
        query_supabase(
            f"""
            INSERT INTO ai_response_cache (cache_key, feature, item_id, model_name, response_json, created_at)
            VALUES (
                {esc_sql(cache_key)},
                {esc_sql(feature)},
                {esc_sql((item_id or '')[:120])},
                {esc_sql(LOCAL_AI_MODEL_LABEL)},
                {esc_sql(json_str)}::jsonb,
                NOW()
            )
            ON CONFLICT (cache_key) DO UPDATE SET
                response_json = EXCLUDED.response_json,
                model_name = EXCLUDED.model_name,
                created_at = NOW();
            """
        )
    except Exception:
        pass


def _log_ai_usage(
    user: Optional[Dict[str, Any]],
    feature: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: int = 0,
    cached_hit: bool = False,
    fallback_used: bool = False,
) -> None:
    try:
        from nepal_news_store import esc_sql, query_supabase
        uid = int((user or {}).get("id") or 0)
        uname = str((user or {}).get("username") or "system")[:80]
        uid_sql = str(uid) if uid > 0 else "NULL"
        query_supabase(
            f"""
            INSERT INTO ai_usage_log (
                user_id, username, feature, model_name, prompt_tokens, completion_tokens,
                latency_ms, cached_hit, fallback_used, created_at
            ) VALUES (
                {uid_sql},
                {esc_sql(uname)},
                {esc_sql(feature)},
                {esc_sql(LOCAL_AI_MODEL_LABEL)},
                {max(0, int(prompt_tokens))},
                {max(0, int(completion_tokens))},
                {max(0, int(latency_ms))},
                {'TRUE' if cached_hit else 'FALSE'},
                {'TRUE' if fallback_used else 'FALSE'},
                NOW()
            );
            """
        )
    except Exception:
        pass


def is_gpu_idle_for_background(idle_secs: float = 15.0) -> bool:
    """
    Returns True only when the local Vulkan GPU is online, circuit breaker is closed,
    no interactive user request ran within `idle_secs`, and the GPU semaphore is free.
    Ensures 24/7 background reclassification never blocks live users.
    """
    if is_ai_circuit_open():
        return False
    if (time.time() - _LAST_INTERACTIVE_AI_TS) < float(idle_secs):
        return False
    if not check_local_ai_server_health(timeout=1.0).get("online"):
        return False
    if not _GPU_SEMAPHORE.acquire(blocking=False):
        return False
    _GPU_SEMAPHORE.release()
    return True


def _call_local_chat_completion(
    messages: List[Dict[str, str]],
    max_tokens: int = 260,
    temperature: float = 0.15,
    interactive: bool = True,
) -> Dict[str, Any]:
    """
    Executes a bounded-concurrency chat completion call against the local Vulkan llama-server.
    If local GPU is offline/circuit-open and Cloudflare Workers AI is configured, automatically
    falls back to Cloudflare Workers AI (Tier 2 free cloud AI).
    """
    global _LAST_INTERACTIVE_AI_TS
    if is_ai_circuit_open():
        if interactive and _is_cf_ai_configured():
            return _call_cf_workers_ai(messages, max_tokens=max_tokens, temperature=temperature)
        return {"ok": False, "error": "circuit_open"}

    if interactive:
        _LAST_INTERACTIVE_AI_TS = time.time()

    acquired = _GPU_SEMAPHORE.acquire(timeout=(LOCAL_AI_QUEUE_TIMEOUT_SECS if interactive else 2.0))
    if not acquired:
        if interactive and _is_cf_ai_configured():
            return _call_cf_workers_ai(messages, max_tokens=max_tokens, temperature=temperature)
        return {"ok": False, "error": "gpu_queue_busy"}

    t0 = time.perf_counter()
    try:
        body = {
            "model": "gemma-3-4b-it",
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": 0.9,
            "stream": False,
        }
        with httpx.Client(timeout=LOCAL_AI_REQUEST_TIMEOUT_SECS) as client:
            resp = client.post(
                f"{_get_local_ai_base_url()}/chat/completions",
                json=body,
                headers=_ai_request_headers(),
            )
            resp.raise_for_status()
            data = resp.json()
        choices = data.get("choices") or []
        text = str(((choices[0].get("message") or {}).get("content") if choices else "") or "").strip()
        usage = data.get("usage") or {}
        latency_ms = int((time.perf_counter() - t0) * 1000)
        if not text:
            _record_ai_failure("empty_response")
            return {"ok": False, "error": "empty_response"}
        _record_ai_success()
        return {
            "ok": True,
            "text": text,
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "latency_ms": latency_ms,
        }
    except Exception as exc:
        _record_ai_failure(type(exc).__name__)
        if interactive and _is_cf_ai_configured():
            cf_res = _call_cf_workers_ai(messages, max_tokens=max_tokens, temperature=temperature)
            if cf_res.get("ok"):
                return cf_res
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _GPU_SEMAPHORE.release()


def _parse_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.IGNORECASE | re.MULTILINE).strip()
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    candidate = m.group(0) if m else cleaned
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def generate_ai_news_brief(
    raw_title: str,
    source_text: str,
    existing_en_headline: str = "",
    source_name: str = "",
    item_id: str = "",
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Generates an abstractive 2-sentence English news brief + clean English headline on the local GPU
    if `user` has AI access. Returns `{"ok": False, "fallback": True, ...}` whenever disabled, over limit,
    or offline so `nepal_summarizer` falls back deterministically to LexRank.
    """
    access = check_user_ai_access(user, feature="brief")
    if not access["allowed"]:
        return {"ok": False, "fallback": True, "reason": access["reason"]}

    scoped_text = re.sub(r"\s+", " ", (source_text or raw_title or "")).strip()[:2400]
    clean_raw_title = re.sub(r"\s+", " ", (raw_title or "")).strip()
    if not scoped_text and not clean_raw_title:
        return {"ok": False, "fallback": True, "reason": "empty_input"}

    ckey = _make_cache_key("brief_v1", item_id or clean_raw_title[:60], f"{clean_raw_title}|{scoped_text[:800]}")
    cached = _get_cached_response(ckey)
    if cached and cached.get("headline_english") and cached.get("brief"):
        _log_ai_usage(user, feature="brief", cached_hit=True)
        return {
            "ok": True,
            "cached": True,
            "headline_english": str(cached["headline_english"]).strip(),
            "brief": str(cached["brief"]).strip(),
            "engine_label": f"{LOCAL_AI_MODEL_LABEL} (Cached)",
        }

    messages = [
        {
            "role": "system",
            "content": (
                "You are a senior Nepal geopolitical news editor. Given a news headline and article text "
                "(in Nepali, Hindi, or English), return ONLY valid JSON with two keys: "
                "\"headline_english\" (concise factual English headline, max 16 words) and "
                "\"brief\" (exact 2-sentence executive summary in clear English, max 420 characters, "
                "preserving exact names, numbers, dates, and institutions without speculation or opinions)."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Outlet: {source_name or 'News Portal'}\n"
                f"Original Headline: {clean_raw_title}\n"
                + (f"Draft English Headline: {existing_en_headline}\n" if existing_en_headline else "")
                + f"Article Text:\n{scoped_text}\n\n"
                "Respond ONLY with JSON: {\"headline_english\": \"...\", \"brief\": \"...\"}"
            ),
        },
    ]

    res = _call_local_chat_completion(messages, max_tokens=240, temperature=0.1)
    if not res.get("ok"):
        _log_ai_usage(user, feature="brief", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    parsed = _parse_json_object(res["text"])
    hl_en = ""
    brief_txt = ""
    if parsed:
        hl_en = re.sub(r"\s+", " ", str(parsed.get("headline_english") or "")).strip().strip("*\"'")
        brief_txt = re.sub(r"\s+", " ", str(parsed.get("brief") or "")).strip()
    else:
        lines = [ln.strip() for ln in res["text"].splitlines() if ln.strip()]
        if lines:
            brief_txt = re.sub(r"\s+", " ", " ".join(lines)).strip()[:450]
            hl_en = existing_en_headline or clean_raw_title

    if not hl_en:
        hl_en = existing_en_headline or clean_raw_title

    # Guardrail: reject output that still contains Devanagari or is trivially short
    if not brief_txt or len(brief_txt) < 35 or _has_devanagari(brief_txt) or _has_devanagari(hl_en):
        _log_ai_usage(
            user,
            feature="brief",
            prompt_tokens=res.get("prompt_tokens", 0),
            completion_tokens=res.get("completion_tokens", 0),
            latency_ms=res.get("latency_ms", 0),
            fallback_used=True,
        )
        return {"ok": False, "fallback": True, "reason": "validation_failed"}

    payload = {"headline_english": hl_en, "brief": brief_txt}
    _save_cached_response(ckey, feature="brief", item_id=item_id or clean_raw_title[:60], payload=payload)
    _log_ai_usage(
        user,
        feature="brief",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        cached_hit=False,
        fallback_used=False,
    )
    return {
        "ok": True,
        "cached": False,
        "headline_english": hl_en,
        "brief": brief_txt,
        "engine_label": LOCAL_AI_MODEL_LABEL,
    }


def generate_ai_social_translation(
    raw_text: str,
    author_name: str = "",
    role: str = "",
    item_id: str = "",
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Idiomatic English translation for non-English X/Facebook posts for AI-enabled users."""
    access = check_user_ai_access(user, feature="social")
    if not access["allowed"]:
        return {"ok": False, "fallback": True, "reason": access["reason"]}

    clean_src = (raw_text or "").strip()
    if not clean_src:
        return {"ok": False, "fallback": True, "reason": "empty_input"}

    ckey = _make_cache_key("social_tr_v1", item_id or author_name[:40], clean_src[:1000])
    cached = _get_cached_response(ckey)
    if cached and cached.get("content"):
        _log_ai_usage(user, feature="social", cached_hit=True)
        return {
            "ok": True,
            "cached": True,
            "content": str(cached["content"]).strip(),
            "engine_label": f"{LOCAL_AI_MODEL_LABEL} (Cached)",
        }

    messages = [
        {
            "role": "system",
            "content": (
                "Translate the following Nepali or Hindi social media post into natural, accurate English. "
                "Preserve political terminology, proper nouns (e.g. KP Sharma Oli, RSP, CPN-UML, CIAA, Balen), "
                "tone, and paragraph breaks. Output ONLY the translated English text with no commentary."
            ),
        },
        {
            "role": "user",
            "content": (
                (f"Author: {author_name} ({role})\n" if author_name else "")
                + f"Post:\n{clean_src[:1800]}"
            ),
        },
    ]
    res = _call_local_chat_completion(messages, max_tokens=320, temperature=0.1)
    if not res.get("ok"):
        _log_ai_usage(user, feature="social", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    tr_txt = res["text"].strip().strip("\"")
    if not tr_txt or _has_devanagari(tr_txt):
        _log_ai_usage(user, feature="social", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": "validation_failed"}

    _save_cached_response(ckey, feature="social", item_id=item_id or author_name[:40], payload={"content": tr_txt})
    _log_ai_usage(
        user,
        feature="social",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
    )
    return {
        "ok": True,
        "cached": False,
        "content": tr_txt,
        "engine_label": LOCAL_AI_MODEL_LABEL,
    }


def stream_ask_the_monitor(
    question: str,
    context_items: List[Dict[str, Any]],
    timeframe_label: str = "",
    user: Optional[Dict[str, Any]] = None,
) -> Generator[str, None, None]:
    """
    Streams an executive answer grounded strictly in `context_items` for `st.write_stream`.
    Cites numbered items `[1]`, `[2]`, etc.
    """
    access = check_user_ai_access(user, feature="qa")
    if not access["allowed"]:
        reason = access["reason"]
        if reason == "daily_limit_reached":
            yield "Your 24-hour AI request quota has been reached. Ask an administrator to adjust your limit in Settings."
        else:
            yield "AI Analysis is not enabled for your account. Contact an administrator to request access."
        return

    if not context_items:
        yield "No matching monitored stories or social posts were found in the active timeframe to answer this question."
        return

    ctx_lines: List[str] = []
    for idx, it in enumerate(context_items[:12], 1):
        stream_lbl = str(it.get("stream") or "News")
        src = str(it.get("source") or "")
        cat = str(it.get("category") or "")
        ts = str(it.get("timestamp") or "")
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:160]
        snip = re.sub(r"\s+", " ", str(it.get("summary") or it.get("content") or "")).strip()[:260]
        ctx_lines.append(f"[{idx}] ({stream_lbl} · {src} · {cat} · {ts}) {hl} — {snip}")

    messages = [
        {
            "role": "system",
            "content": (
                "You are the Nepal Media & Geopolitical Intelligence Analyst. Answer the user's question "
                "concisely using ONLY the numbered monitored items below. Cite sources inline as [1], [2], etc. "
                "Group key takeaways clearly in bullet points. If the provided items do not contain the answer, "
                "state that clearly without guessing."
            ),
        },
        {
            "role": "user",
            "content": (
                (f"Active Window: {timeframe_label}\n" if timeframe_label else "")
                + "Monitored Evidence:\n"
                + "\n".join(ctx_lines)
                + f"\n\nAnalyst Question: {question.strip()}"
            ),
        },
    ]

    acquired = _GPU_SEMAPHORE.acquire(timeout=LOCAL_AI_QUEUE_TIMEOUT_SECS)
    if not acquired:
        yield "The local GPU is currently busy serving other requests. Please try again in a few seconds."
        return

    t0 = time.perf_counter()
    approx_out_chars = 0
    try:
        payload = {
            "model": "gemma-3-4b-it",
            "messages": messages,
            "max_tokens": 520,
            "temperature": 0.2,
            "stream": True,
        }
        with httpx.Client(timeout=60.0) as client:
            with client.stream(
                "POST",
                f"{_get_local_ai_base_url()}/chat/completions",
                json=payload,
                headers=_ai_request_headers(),
            ) as resp:
                resp.raise_for_status()
                for raw_line in resp.iter_lines():
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    data_part = line[5:].strip()
                    if data_part == "[DONE]":
                        break
                    try:
                        chunk_obj = json.loads(data_part)
                        choices = chunk_obj.get("choices") or []
                        delta = (choices[0].get("delta") or {}).get("content") if choices else ""
                        if delta:
                            approx_out_chars += len(delta)
                            yield delta
                    except Exception:
                        continue
        _record_ai_success()
        _log_ai_usage(
            user,
            feature="qa",
            prompt_tokens=sum(len(m["content"]) for m in messages) // 4,
            completion_tokens=max(1, approx_out_chars // 4),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response is not None else 0
        _log_ai_usage(user, feature="qa", fallback_used=True)
        if code in (401, 403):
            yield (
                "\n\n*(Authentication error `401 Unauthorized` from Local GPU tunnel. "
                "Verify `LOCAL_AI_API_KEY` in Streamlit Cloud Secrets matches your host `.env`, or restart `run_local_tunnel.sh` to auto-sync it.)*"
            )
        else:
            _record_ai_failure(f"HTTP_{code}")
            yield f"\n\n*(Local GPU server returned HTTP {code}. Please retry in a few seconds.)*"
    except Exception as exc:
        _record_ai_failure(type(exc).__name__)
        if _is_cf_ai_configured():
            cf_res = _call_cf_workers_ai(messages, max_tokens=520, temperature=0.2)
            if cf_res.get("ok") and cf_res.get("text"):
                _log_ai_usage(
                    user,
                    feature="qa",
                    prompt_tokens=cf_res.get("prompt_tokens", 0),
                    completion_tokens=cf_res.get("completion_tokens", 0),
                    latency_ms=cf_res.get("latency_ms", 0),
                )
                yield cf_res["text"] + "\n\n*(Answered via **Cloudflare Workers AI · Free Tier** while Local GPU is offline.)*"
                return
        _log_ai_usage(user, feature="qa", fallback_used=True)
        yield (
            "\n\n*(Local Vulkan GPU server is currently offline or unreachable. "
            "An administrator can start it in **Settings → Local AI Engine** or via `./run_local_ai.sh`.)*"
        )
    finally:
        _GPU_SEMAPHORE.release()


def generate_ai_trending_headlines(
    items: List[Dict[str, Any]],
    max_bullets: int = 6,
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Synthesizes crisp 'Today's Top Trending News' headlines for the Executive Word Digest."""
    access = check_user_ai_access(user, feature="digest")
    if not access["allowed"]:
        return {"ok": False, "reason": access["reason"], "headlines": []}
    if not items:
        return {"ok": False, "reason": "no_items", "headlines": []}

    sample_lines = []
    for idx, it in enumerate(items[:20], 1):
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:140]
        cat = str(it.get("app_category") or it.get("category") or "")
        src = str(it.get("source") or "")
        if hl:
            sample_lines.append(f"{idx}. [{cat} | {src}] {hl}")

    messages = [
        {
            "role": "system",
            "content": (
                f"Select and synthesize the top {max_bullets} most consequential Nepal news developments "
                "from the list below into crisp, single-line editorial English headlines (max 16 words each, "
                "no numbering, no bullets, no Devanagari). Return ONLY JSON: {\"headlines\": [\"...\", ...]}"
            ),
        },
        {"role": "user", "content": "\n".join(sample_lines)},
    ]
    res = _call_local_chat_completion(messages, max_tokens=260, temperature=0.15)
    if not res.get("ok"):
        _log_ai_usage(user, feature="digest", fallback_used=True)
        return {"ok": False, "reason": str(res.get("error") or "ai_unavailable"), "headlines": []}

    parsed = _parse_json_object(res["text"])
    out_list: List[str] = []
    if parsed and isinstance(parsed.get("headlines"), list):
        for h in parsed["headlines"]:
            ch = re.sub(r"^[\-\•\*\d\.\)\s]+", "", str(h or "").strip()).strip()
            if ch and not _has_devanagari(ch):
                out_list.append(ch)
    if not out_list:
        for ln in res["text"].splitlines():
            ch = re.sub(r"^[\-\•\*\d\.\)\s]+", "", ln.strip()).strip().strip("\"")
            if len(ch) > 15 and not _has_devanagari(ch) and not ch.startswith("{"):
                out_list.append(ch)

    out_list = out_list[:max_bullets]
    if not out_list:
        return {"ok": False, "reason": "parse_failed", "headlines": []}

    _log_ai_usage(
        user,
        feature="digest",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
    )
    return {"ok": True, "headlines": out_list, "engine_label": LOCAL_AI_MODEL_LABEL}


def triage_indian_borderline_article(
    title: str,
    summary: str = "",
    full_content: str = "",
    source: str = "",
    link: str = "",
    item_id: str = "",
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Evaluates a borderline (0.40-0.65) Indian Press article on the Local Vulkan GPU
    to decide whether Nepal is a substantive subject ('substantive') vs an incidental/passing
    mention ('excluded'), returning a 1-line editorial reason.
    """
    access = check_user_ai_access(user, feature="triage")
    if not access["allowed"]:
        return {"ok": False, "fallback": True, "reason": access["reason"]}

    clean_title = re.sub(r"\s+", " ", (title or "")).strip()
    body_snip = re.sub(r"\s+", " ", (full_content or summary or "")).strip()[:1200]
    if not clean_title:
        return {"ok": False, "fallback": True, "reason": "empty_title"}

    ckey = _make_cache_key("indian_triage_v1", item_id or link or clean_title[:50], f"{clean_title}|{body_snip[:500]}")
    cached = _get_cached_response(ckey)
    if cached and cached.get("verdict") in ("substantive", "excluded"):
        _log_ai_usage(user, feature="triage", cached_hit=True)
        return {
            "ok": True,
            "cached": True,
            "verdict": str(cached["verdict"]),
            "reason": str(cached.get("reason") or "").strip(),
            "engine_label": f"{LOCAL_AI_MODEL_LABEL} (Cached)",
        }

    messages = [
        {
            "role": "system",
            "content": (
                "You are an editorial analyst for a Nepal geopolitical monitor. Determine whether this Indian "
                "news article is SUBSTANTIVELY about Nepal (bilateral ties, diplomacy, border, trade, hydropower, "
                "Nepal politics/economy/security) OR merely an INCIDENTAL/PASSING mention (e.g., domestic Indian "
                "crime/weather/politics or a multi-country list mentioning Nepal in passing). "
                "Return ONLY valid JSON: {\"verdict\": \"substantive\" or \"excluded\", \"reason\": \"concise 1-line reason\"}"
            ),
        },
        {
            "role": "user",
            "content": (
                f"Outlet: {source or 'Indian Media'}\n"
                f"Headline: {clean_title}\n"
                f"Text: {body_snip or clean_title}\n"
                "JSON:"
            ),
        },
    ]
    res = _call_local_chat_completion(messages, max_tokens=120, temperature=0.1)
    if not res.get("ok"):
        _log_ai_usage(user, feature="triage", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    parsed = _parse_json_object(res["text"])
    verdict = ""
    why = ""
    if parsed:
        raw_v = str(parsed.get("verdict") or "").strip().lower()
        if raw_v in ("substantive", "relevant", "keep", "accept"):
            verdict = "substantive"
        elif raw_v in ("excluded", "incidental", "reject", "noise"):
            verdict = "excluded"
        why = re.sub(r"\s+", " ", str(parsed.get("reason") or "")).strip()[:220]

    if verdict not in ("substantive", "excluded"):
        _log_ai_usage(user, feature="triage", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": "parse_failed"}

    payload = {"verdict": verdict, "reason": why or f"AI verdict: {verdict}"}
    _save_cached_response(ckey, feature="triage", item_id=item_id or link or clean_title[:50], payload=payload)
    _log_ai_usage(
        user,
        feature="triage",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
    )
    return {
        "ok": True,
        "cached": False,
        "verdict": verdict,
        "reason": payload["reason"],
        "engine_label": LOCAL_AI_MODEL_LABEL,
    }


def reclassify_uncategorized_story(
    title: str,
    summary: str = "",
    source: str = "",
    item_id: str = "",
    user: Optional[Dict[str, Any]] = None,
    interactive: bool = True,
) -> Dict[str, Any]:
    """
    Maps an 'Uncategorized' story into the canonical 7+2 Nepal Media taxonomy using Gemma 3 4B,
    preserving fast keyword rules for the 90%+ of stories that already match cleanly.
    """
    from nepal_config import STRUCTURED_CATEGORIES, canonical_category

    access = check_user_ai_access(user, feature="classify")
    if not access["allowed"]:
        return {"ok": False, "fallback": True, "reason": access["reason"]}

    clean_title = re.sub(r"\s+", " ", (title or "")).strip()
    snip = re.sub(r"\s+", " ", (summary or "")).strip()[:900]
    if not clean_title and not snip:
        return {"ok": False, "fallback": True, "reason": "empty_input"}

    ckey = _make_cache_key("reclassify_v1", item_id or clean_title[:50], f"{clean_title}|{snip[:400]}")
    cached = _get_cached_response(ckey)
    if cached and cached.get("category") in STRUCTURED_CATEGORIES:
        _log_ai_usage(user, feature="classify", cached_hit=True)
        return {
            "ok": True,
            "cached": True,
            "category": str(cached["category"]),
            "reason": str(cached.get("reason") or "").strip(),
            "engine_label": f"{LOCAL_AI_MODEL_LABEL} (Cached)",
        }

    cats_desc = (
        "1. India in Nepal (India-Nepal ties, Indian embassy/projects/border/bilateral deals)\n"
        "2. China in Nepal (China-Nepal ties, BRI, Chinese embassy/projects/border)\n"
        "3. Bangladesh in Nepal (Bangladesh-Nepal ties, 40MW power trade, transit)\n"
        "4. Pakistan in Nepal (Pakistan-Nepal diplomatic, SAARC, trade)\n"
        "5. Nepal Internal (Nepal domestic politics, govt, parliament, judiciary, security, disasters, society)\n"
        "6. Nepal-External (Nepal relations with US, EU, UN, Japan, Gulf, multilateral bodies)\n"
        "7. Economy (Nepal markets, NEPSE, NRB, banking, inflation, budget, trade)\n"
        "8. International News (global news with no substantive Nepal link)\n"
        "9. Uncategorized (only if truly impossible to classify)"
    )
    messages = [
        {
            "role": "system",
            "content": (
                "Classify this news item into EXACTLY ONE of the 9 categories below. "
                "Return ONLY valid JSON: {\"category\": \"<exact category name>\", \"reason\": \"short reason\"}\n"
                + cats_desc
            ),
        },
        {
            "role": "user",
            "content": f"Source: {source or 'Portal'}\nHeadline: {clean_title}\nExcerpt: {snip}",
        },
    ]
    res = _call_local_chat_completion(messages, max_tokens=110, temperature=0.05, interactive=interactive)
    if not res.get("ok"):
        _log_ai_usage(user, feature="classify", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    parsed = _parse_json_object(res["text"])
    raw_cat = str((parsed or {}).get("category") or "").strip()
    canon_cat = canonical_category(raw_cat)
    if canon_cat not in STRUCTURED_CATEGORIES:
        _log_ai_usage(user, feature="classify", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": "invalid_category"}

    why = re.sub(r"\s+", " ", str((parsed or {}).get("reason") or "")).strip()[:180]
    payload = {"category": canon_cat, "reason": why or "Classified by Local GPU AI"}
    _save_cached_response(ckey, feature="classify", item_id=item_id or clean_title[:50], payload=payload)
    _log_ai_usage(
        user,
        feature="classify",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
    )
    return {
        "ok": True,
        "cached": False,
        "category": canon_cat,
        "reason": payload["reason"],
        "engine_label": LOCAL_AI_MODEL_LABEL,
    }


def verify_social_alert_sentiment(
    text: str,
    author_name: str = "",
    role: str = "",
    current_sentiment: str = "Alert / Critical",
    item_id: str = "",
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Verifies on-demand whether a social post (especially one keyword-flagged as 'Alert / Critical')
    is a genuine crisis/security/policy alert vs sarcasm, partisan rhetoric, Positive, or Neutral.
    """
    access = check_user_ai_access(user, feature="sentiment")
    if not access["allowed"]:
        return {"ok": False, "fallback": True, "reason": access["reason"]}

    clean_txt = re.sub(r"\s+", " ", (text or "")).strip()[:1200]
    if not clean_txt:
        return {"ok": False, "fallback": True, "reason": "empty_text"}

    ckey = _make_cache_key("social_senti_v1", item_id or author_name[:40], clean_txt[:600])
    cached = _get_cached_response(ckey)
    if cached and cached.get("sentiment") in ("Alert / Critical", "Neutral", "Positive"):
        _log_ai_usage(user, feature="sentiment", cached_hit=True)
        return {
            "ok": True,
            "cached": True,
            "sentiment": str(cached["sentiment"]),
            "is_sarcasm_or_rhetoric": bool(cached.get("is_sarcasm_or_rhetoric")),
            "reason": str(cached.get("reason") or "").strip(),
            "engine_label": f"{LOCAL_AI_MODEL_LABEL} (Cached)",
        }

    messages = [
        {
            "role": "system",
            "content": (
                "Analyze this Nepali/English social media post. Keyword rules flagged it as "
                f"'{current_sentiment}'. Determine if it is:\n"
                "- \"Alert / Critical\": genuine disaster, violence, arrest, major diplomatic crisis, or urgent policy failure\n"
                "- \"Neutral\": routine political opinion, sarcasm, rhetorical criticism, or commentary\n"
                "- \"Positive\": constructive achievement, agreement, praise, or good news\n"
                "Return ONLY JSON: {\"sentiment\": \"Alert / Critical\"|\"Neutral\"|\"Positive\", "
                "\"is_sarcasm_or_rhetoric\": true|false, \"reason\": \"short 1-line explanation\"}"
            ),
        },
        {
            "role": "user",
            "content": (
                (f"Author: {author_name} ({role})\n" if author_name else "")
                + f"Post: {clean_txt}"
            ),
        },
    ]
    res = _call_local_chat_completion(messages, max_tokens=130, temperature=0.1)
    if not res.get("ok"):
        _log_ai_usage(user, feature="sentiment", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    parsed = _parse_json_object(res["text"])
    senti = str((parsed or {}).get("sentiment") or "").strip()
    if senti not in ("Alert / Critical", "Neutral", "Positive"):
        low = senti.lower()
        if "alert" in low or "critical" in low:
            senti = "Alert / Critical"
        elif "pos" in low:
            senti = "Positive"
        elif "neu" in low:
            senti = "Neutral"
        else:
            _log_ai_usage(user, feature="sentiment", fallback_used=True)
            return {"ok": False, "fallback": True, "reason": "parse_failed"}

    is_rhet = bool((parsed or {}).get("is_sarcasm_or_rhetoric", False))
    why = re.sub(r"\s+", " ", str((parsed or {}).get("reason") or "")).strip()[:200]
    payload = {"sentiment": senti, "is_sarcasm_or_rhetoric": is_rhet, "reason": why or f"Verified as {senti}"}
    _save_cached_response(ckey, feature="sentiment", item_id=item_id or author_name[:40], payload=payload)
    _log_ai_usage(
        user,
        feature="sentiment",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
    )
    return {
        "ok": True,
        "cached": False,
        "sentiment": senti,
        "is_sarcasm_or_rhetoric": is_rhet,
        "reason": payload["reason"],
        "engine_label": LOCAL_AI_MODEL_LABEL,
    }


def vet_pending_social_account(
    handle: str,
    name: str = "",
    platform: str = "x",
    sample_posts: Optional[List[str]] = None,
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Analyzes 3-5 sample posts for a pending_verification social account and drafts its
    canonical `category`, `role`, `profile_brief`, and Nepal public-affairs relevance.
    """
    from nepal_config import CANONICAL_X_CATEGORIES

    access = check_user_ai_access(user, feature="vetting")
    if not access["allowed"]:
        return {"ok": False, "fallback": True, "reason": access["reason"]}

    clean_h = (handle or "").lstrip("@").strip()
    posts_list = [re.sub(r"\s+", " ", str(p or "")).strip()[:260] for p in (sample_posts or []) if str(p or "").strip()][:5]
    sample_block = "\n".join(f"- {p}" for p in posts_list) if posts_list else "(No stored sample posts yet; infer from handle/name only if obvious.)"

    ckey = _make_cache_key("vet_acct_v1", f"{platform}:{clean_h}", "|".join(posts_list)[:600])
    cached = _get_cached_response(ckey)
    if cached and cached.get("category") in CANONICAL_X_CATEGORIES:
        _log_ai_usage(user, feature="vetting", cached_hit=True)
        return {
            "ok": True,
            "cached": True,
            "category": str(cached["category"]),
            "role": str(cached.get("role") or ""),
            "profile_brief": str(cached.get("profile_brief") or ""),
            "nepal_relevant": bool(cached.get("nepal_relevant", True)),
            "risk_note": str(cached.get("risk_note") or ""),
            "engine_label": f"{LOCAL_AI_MODEL_LABEL} (Cached)",
        }

    cats_list = "\n".join(f"- {c}" for c in CANONICAL_X_CATEGORIES)
    messages = [
        {
            "role": "system",
            "content": (
                "You are vetting a discovered social media account for a Nepal public-affairs monitor. "
                "Choose `category` from ONLY this exact list:\n"
                f"{cats_list}\n"
                "Return ONLY valid JSON with keys: "
                "\"category\", \"role\" (2-6 words, e.g. 'Nepali Political Commentator'), "
                "\"profile_brief\" (1 concise sentence in English), "
                "\"nepal_relevant\" (true/false), \"risk_note\" (short note if spam/bot/off-topic, else 'Clean')."
            ),
        },
        {
            "role": "user",
            "content": f"Platform: {platform}\nHandle: {clean_h}\nName: {name or clean_h}\nSample Posts:\n{sample_block}",
        },
    ]
    res = _call_local_chat_completion(messages, max_tokens=200, temperature=0.1)
    if not res.get("ok"):
        _log_ai_usage(user, feature="vetting", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    parsed = _parse_json_object(res["text"])
    if not parsed:
        _log_ai_usage(user, feature="vetting", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": "parse_failed"}

    raw_cat = str(parsed.get("category") or "").strip()
    matched_cat = next((c for c in CANONICAL_X_CATEGORIES if c.lower() == raw_cat.lower()), "Civil Society and Public Voices")
    role_str = re.sub(r"\s+", " ", str(parsed.get("role") or "Public Affairs Voice")).strip()[:80]
    brief_str = re.sub(r"\s+", " ", str(parsed.get("profile_brief") or role_str)).strip()[:220]
    nepal_rel = bool(parsed.get("nepal_relevant", True))
    risk_note = re.sub(r"\s+", " ", str(parsed.get("risk_note") or "Clean")).strip()[:140]

    payload = {
        "category": matched_cat,
        "role": role_str,
        "profile_brief": brief_str,
        "nepal_relevant": nepal_rel,
        "risk_note": risk_note,
    }
    _save_cached_response(ckey, feature="vetting", item_id=f"{platform}:{clean_h}", payload=payload)
    _log_ai_usage(
        user,
        feature="vetting",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
    )
    return {"ok": True, "cached": False, "engine_label": LOCAL_AI_MODEL_LABEL, **payload}


def generate_whatsapp_roundup_draft(
    items: List[Dict[str, Any]],
    period_label: str = "Morning",
    max_stories: int = 7,
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Summarizes the top 5-8 selected headlines into a single ready-to-send WhatsApp group briefing.
    Falls back cleanly to a structured deterministic roundup if GPU is offline or user is not AI-enabled.
    """
    picked = [it for it in (items or []) if not it.get("is_related_child")][:max(1, min(8, int(max_stories or 7)))]
    if not picked:
        return {"ok": False, "draft_text": "", "error": "No stories selected."}

    def _deterministic_fallback() -> str:
        lines = [f"*🇳🇵 NEPAL {period_label.upper()} BRIEFING*", ""]
        for idx, it in enumerate(picked, 1):
            hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()
            src = str(it.get("source") or "").strip()
            cat = str(it.get("app_category") or it.get("category") or "").strip()
            lnk = str(it.get("link") or "").strip()
            lines.append(f"{idx}. *{hl}* ({src} · {cat})")
            if lnk:
                lines.append(lnk)
        return "\n".join(lines).strip()

    access = check_user_ai_access(user, feature="whatsapp_roundup")
    if not access["allowed"]:
        return {
            "ok": True,
            "ai_powered": False,
            "draft_text": _deterministic_fallback(),
            "story_count": len(picked),
            "engine_label": "Standard Template",
        }

    story_lines = []
    for idx, it in enumerate(picked, 1):
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:150]
        src = str(it.get("source") or "").strip()
        cat = str(it.get("app_category") or it.get("category") or "").strip()
        snip = re.sub(r"\s+", " ", str(it.get("content") or it.get("summary") or "")).strip()[:180]
        lnk = str(it.get("link") or "").strip()
        story_lines.append(f"{idx}. [{cat} | {src}] {hl} — {snip} | URL: {lnk}")

    messages = [
        {
            "role": "system",
            "content": (
                f"Create a concise WhatsApp {period_label} executive news roundup from these {len(picked)} stories. "
                "Format for WhatsApp:\n"
                f"- Start with: *🇳🇵 NEPAL {period_label.upper()} BRIEFING*\n"
                "- Numbered items 1..N, each with a bold 1-line English takeaway + (Source) and the exact URL on the next line.\n"
                "- Keep total length crisp (~1500 chars), factual, and strictly in English."
            ),
        },
        {"role": "user", "content": "\n".join(story_lines)},
    ]
    res = _call_local_chat_completion(messages, max_tokens=520, temperature=0.15)
    if not res.get("ok"):
        _log_ai_usage(user, feature="whatsapp_roundup", fallback_used=True)
        return {
            "ok": True,
            "ai_powered": False,
            "draft_text": _deterministic_fallback(),
            "story_count": len(picked),
            "engine_label": "Standard Template (GPU Fallback)",
        }

    draft_txt = res["text"].strip()
    if not draft_txt or _has_devanagari(draft_txt):
        _log_ai_usage(user, feature="whatsapp_roundup", fallback_used=True)
        return {
            "ok": True,
            "ai_powered": False,
            "draft_text": _deterministic_fallback(),
            "story_count": len(picked),
            "engine_label": "Standard Template (Fallback)",
        }

    _log_ai_usage(
        user,
        feature="whatsapp_roundup",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
    )
    return {
        "ok": True,
        "ai_powered": True,
        "draft_text": draft_txt,
        "story_count": len(picked),
        "engine_label": LOCAL_AI_MODEL_LABEL,
    }


def translate_article_chunked_ai(
    raw_title: str,
    paragraphs: List[str],
    source_lang: str = "ne",
    item_id: str = "",
    user: Optional[Dict[str, Any]] = None,
    on_progress: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Translates a full-length Nepali/Hindi article to English in safe ~1,200-char paragraph chunks
    using the Local Vulkan GPU (`Gemma 3 4B`), keeping every call well inside the 4096 context cap
    and caching the complete translation in Postgres so repeat reads take 0 GPU load.
    """
    access = check_user_ai_access(user, feature="brief")
    if not access["allowed"]:
        return {"ok": False, "fallback": True, "reason": access["reason"]}

    clean_title = re.sub(r"\s+", " ", (raw_title or "")).strip()
    clean_paras = [re.sub(r"\s+", " ", str(p or "")).strip() for p in (paragraphs or []) if str(p or "").strip()]
    if not clean_paras and not clean_title:
        return {"ok": False, "fallback": True, "reason": "empty_input"}

    joined_src = "\n\n".join(clean_paras)
    ckey = _make_cache_key("fulltext_tr_v1", item_id or clean_title[:50], f"{clean_title}|{joined_src[:1200]}|{len(joined_src)}")
    cached = _get_cached_response(ckey)
    if cached and (cached.get("translated_text") or cached.get("translated_title")):
        _log_ai_usage(user, feature="brief", cached_hit=True)
        return {
            "ok": True,
            "cached": True,
            "translated_title": str(cached.get("translated_title") or "").strip(),
            "translated_text": str(cached.get("translated_text") or "").strip(),
            "engine_label": f"{LOCAL_AI_MODEL_LABEL} (Cached)",
        }

    # Group paragraphs into ~1,200-char chunks so prompt + output fit comfortably inside 4096 context
    chunks: List[str] = []
    cur_buf: List[str] = []
    cur_len = 0
    for p in clean_paras:
        if cur_buf and (cur_len + len(p) + 2 > 1200):
            chunks.append("\n\n".join(cur_buf))
            cur_buf = [p]
            cur_len = len(p)
        else:
            cur_buf.append(p)
            cur_len += len(p) + (2 if cur_buf else 0)
    if cur_buf:
        chunks.append("\n\n".join(cur_buf))

    total_steps = (1 if (clean_title and _has_devanagari(clean_title)) else 0) + len(chunks)
    done_steps = 0
    tot_in_tok = 0
    tot_out_tok = 0
    tot_ms = 0

    def _prog(msg: str) -> None:
        if on_progress and total_steps > 0:
            try:
                on_progress(msg, min(0.95, max(0.1, done_steps / total_steps)))
            except Exception:
                pass

    translated_title = clean_title
    if clean_title and _has_devanagari(clean_title):
        _prog("AI translating headline…")
        hl_res = _call_local_chat_completion(
            [
                {
                    "role": "system",
                    "content": (
                        f"Translate this {('Hindi' if source_lang == 'hi' else 'Nepali')} news headline into concise, "
                        "accurate journalistic English. Preserve proper nouns and numbers. Output ONLY the English headline."
                    ),
                },
                {"role": "user", "content": clean_title},
            ],
            max_tokens=90,
            temperature=0.1,
        )
        if not hl_res.get("ok") or _has_devanagari(hl_res.get("text", "")):
            _log_ai_usage(user, feature="brief", fallback_used=True)
            return {"ok": False, "fallback": True, "reason": str(hl_res.get("error") or "headline_failed")}
        translated_title = re.sub(r"\s+", " ", hl_res["text"]).strip().strip("\"")
        tot_in_tok += hl_res.get("prompt_tokens", 0)
        tot_out_tok += hl_res.get("completion_tokens", 0)
        tot_ms += hl_res.get("latency_ms", 0)
        done_steps += 1

    translated_chunks: List[str] = []
    for idx_c, ch_txt in enumerate(chunks, 1):
        _prog(f"AI translating section {idx_c}/{len(chunks)}…")
        if not _has_devanagari(ch_txt):
            translated_chunks.append(ch_txt)
            done_steps += 1
            continue
        ch_res = _call_local_chat_completion(
            [
                {
                    "role": "system",
                    "content": (
                        f"Translate these {('Hindi' if source_lang == 'hi' else 'Nepali')} news paragraphs into clear, "
                        "accurate journalistic English. Preserve paragraph breaks, dates, numbers, and proper nouns. "
                        "Output ONLY the translated English paragraphs with no commentary."
                    ),
                },
                {"role": "user", "content": ch_txt},
            ],
            max_tokens=560,
            temperature=0.1,
        )
        if not ch_res.get("ok") or _has_devanagari(ch_res.get("text", "")):
            _log_ai_usage(
                user,
                feature="brief",
                prompt_tokens=tot_in_tok,
                completion_tokens=tot_out_tok,
                latency_ms=tot_ms,
                fallback_used=True,
            )
            return {"ok": False, "fallback": True, "reason": str(ch_res.get("error") or "chunk_failed")}
        translated_chunks.append(ch_res["text"].strip())
        tot_in_tok += ch_res.get("prompt_tokens", 0)
        tot_out_tok += ch_res.get("completion_tokens", 0)
        tot_ms += ch_res.get("latency_ms", 0)
        done_steps += 1

    full_tr = "\n\n".join(c for c in translated_chunks if c).strip()
    if not full_tr and not translated_title:
        return {"ok": False, "fallback": True, "reason": "empty_translation"}

    payload = {"translated_title": translated_title, "translated_text": full_tr}
    _save_cached_response(ckey, feature="brief", item_id=item_id or clean_title[:50], payload=payload)
    _log_ai_usage(
        user,
        feature="brief",
        prompt_tokens=tot_in_tok,
        completion_tokens=tot_out_tok,
        latency_ms=tot_ms,
    )
    return {
        "ok": True,
        "cached": False,
        "translated_title": translated_title,
        "translated_text": full_tr,
        "engine_label": LOCAL_AI_MODEL_LABEL,
    }


def generate_custom_intelligence_report(
    items: List[Dict[str, Any]],
    report_title: str,
    template_name: str = "Executive Geopolitical Brief",
    custom_instructions: str = "",
    metrics_summary: str = "",
    timeframe_label: str = "",
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Synthesizes a structured executive intelligence report grounded in `items` and `metrics_summary`,
    tailored to `template_name` and the user's `custom_instructions`. Falls back deterministically
    to a structured analytical digest when AI is disabled or offline.
    """
    clean_items = [it for it in (items or []) if isinstance(it, dict)]
    if not clean_items:
        return {"ok": False, "error": "no_items", "report_markdown": "", "ai_powered": False}

    def _deterministic_report() -> Dict[str, Any]:
        from collections import Counter

        by_cat: Counter = Counter()
        by_stream: Counter = Counter()
        by_tone: Counter = Counter()
        for it in clean_items:
            by_cat[str(it.get("category") or "Uncategorized")] += 1
            by_stream[str(it.get("stream") or "News")] += 1
            by_tone[str(it.get("tone") or it.get("sentiment") or "Neutral")] += 1

        lines = [
            f"## {report_title}",
            f"**Window:** {timeframe_label or 'Active Timeframe'}  |  **Template:** {template_name}  |  **Sample:** {len(clean_items)} items",
            "",
            "### 1. Executive Coverage & Sentiment Snapshot",
        ]
        if metrics_summary:
            lines.append(metrics_summary)
        cat_line = ", ".join(f"**{k}** ({v})" for k, v in by_cat.most_common(6))
        stream_line = ", ".join(f"**{k}** ({v})" for k, v in by_stream.most_common())
        tone_line = ", ".join(f"**{k}** ({v})" for k, v in by_tone.most_common())
        lines.extend([
            f"- **Streams Covered:** {stream_line}",
            f"- **Primary Tracks:** {cat_line}",
            f"- **Tone & Sentiment Mix:** {tone_line}",
            "",
            "### 2. Key Developments by Track",
        ])
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for it in clean_items[:24]:
            grouped.setdefault(str(it.get("category") or "General"), []).append(it)
        for cat_name, grp in grouped.items():
            lines.append(f"#### {cat_name}")
            for idx_g, g_it in enumerate(grp[:5], 1):
                hl = re.sub(r"\s+", " ", str(g_it.get("headline_en") or g_it.get("title") or "")).strip()[:180]
                src = str(g_it.get("source") or "Source")
                tone = str(g_it.get("tone") or g_it.get("sentiment") or "Neutral")
                lines.append(f"- **{hl}** — *{src}* (`{tone}`)")
            lines.append("")
        return {
            "ok": True,
            "ai_powered": False,
            "engine_label": "Deterministic Analytical Engine",
            "report_markdown": "\n".join(lines).strip(),
        }

    access = check_user_ai_access(user, feature="digest")
    if not access["allowed"]:
        return _deterministic_report()

    ctx_lines: List[str] = []
    for idx, it in enumerate(clean_items[:18], 1):
        st_lbl = str(it.get("stream") or "News")
        src = str(it.get("source") or "")
        cat = str(it.get("category") or "")
        tone = str(it.get("tone") or it.get("sentiment") or "Neutral")
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:150]
        snip = re.sub(r"\s+", " ", str(it.get("summary") or "")).strip()[:190]
        ctx_lines.append(f"[{idx}] ({st_lbl} | {src} | {cat} | Tone: {tone}) {hl} — {snip}")

    template_guidance = {
        "Executive Geopolitical Brief": (
            "Structure into: 1) Executive Assessment, 2) Bilateral & Geopolitical Dynamics (India, China, External), "
            "3) Media vs. Social Sentiment Signals, and 4) Watchlist & Implications."
        ),
        "Bilateral Deep-Dive (India / China / External)": (
            "Structure into: 1) Key Bilateral Developments, 2) Cross-Border Press vs. Domestic Framing, "
            "3) Diplomatic/Economic Friction & Cooperation Points, and 4) Outlook."
        ),
        "Media vs. Social Sentiment Assessment": (
            "Structure into: 1) Mainstream Press Tone Overview, 2) Social Media Public Mood & Alert Signals, "
            "3) Narrative Divergence (where public reaction differs from press), and 4) Key Voices."
        ),
        "Daily Diplomatic Situation Report (SITREP)": (
            "Use crisp diplomatic SITREP headings: 1) BLUF (Bottom Line Up Front), 2) Political & Security Updates, "
            "3) Foreign & Economic Relations, 4) Public & Social Pulse."
        ),
        "Custom User Specification": "Follow the user's custom instructions below precisely for structure, tone, and sections.",
    }.get(template_name, "Use clear markdown headings, concise analytical bullets, and inline [1], [2] citations.")

    user_instr = (custom_instructions or "").strip()
    fp = f"{template_name}|{user_instr}|{timeframe_label}|" + "|".join(ctx_lines[:10])
    ckey = _make_cache_key("custom_report_v1", report_title[:40], fp)
    cached = _get_cached_response(ckey)
    if cached and cached.get("report_markdown"):
        _log_ai_usage(user, feature="digest", cached_hit=True)
        return {
            "ok": True,
            "ai_powered": True,
            "cached": True,
            "engine_label": f"{LOCAL_AI_MODEL_LABEL} (Cached)",
            "report_markdown": str(cached["report_markdown"]),
        }

    messages = [
        {
            "role": "system",
            "content": (
                "You are a senior South Asian Geopolitical & Media Intelligence Analyst writing a professional "
                "briefing on Nepal. Use ONLY the provided monitored evidence and metrics—do not invent facts. "
                "Cite numbered evidence inline like [1], [2]. Write crisp, publication-grade Markdown.\n"
                f"Template Guidance: {template_guidance}"
            ),
        },
        {
            "role": "user",
            "content": (
                f"Report Title: {report_title}\n"
                + (f"Timeframe: {timeframe_label}\n" if timeframe_label else "")
                + (f"Quantitative Snapshot:\n{metrics_summary}\n\n" if metrics_summary else "")
                + (f"User Custom Instructions (HIGHEST PRIORITY):\n{user_instr}\n\n" if user_instr else "")
                + "Monitored Evidence:\n"
                + "\n".join(ctx_lines)
            ),
        },
    ]

    res = _call_local_chat_completion(messages, max_tokens=780, temperature=0.2, interactive=True)
    if not res.get("ok") or not res.get("text"):
        _log_ai_usage(user, feature="digest", fallback_used=True)
        return _deterministic_report()

    md_out = res["text"].strip()
    _save_cached_response(ckey, feature="digest", item_id=report_title[:60], payload={"report_markdown": md_out})
    _log_ai_usage(
        user,
        feature="digest",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
    )
    return {
        "ok": True,
        "ai_powered": True,
        "cached": False,
        "engine_label": LOCAL_AI_MODEL_LABEL,
        "report_markdown": md_out,
    }
