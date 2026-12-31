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
import concurrent.futures
import contextlib
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
from typing import Any, Dict, Generator, Iterator, List, Optional, Tuple

import httpx

from nepal_config import _has_devanagari

logger = logging.getLogger("nepal_ai")

LOCAL_AI_ROOT = os.path.expanduser(os.getenv("LOCAL_AI_ROOT", "~/.local/llama-vulkan"))
LOCAL_AI_BIN = os.path.expanduser(
    os.getenv("LOCAL_AI_BIN", os.path.join(LOCAL_AI_ROOT, "build", "bin", "llama-server"))
)
_DEFAULT_GGUF_NAME = "google_gemma-4-E2B-it-Q4_K_M.gguf"


def _resolve_default_model_path() -> str:
    env_path = os.getenv("LOCAL_AI_MODEL_PATH", "").strip()
    if env_path:
        return os.path.expanduser(env_path)
    preferred = os.path.join(LOCAL_AI_ROOT, "models", _DEFAULT_GGUF_NAME)
    if os.path.isfile(preferred):
        return preferred
    models_dir = os.path.join(LOCAL_AI_ROOT, "models")
    if os.path.isdir(models_dir):
        try:
            ggufs = sorted(
                f for f in os.listdir(models_dir)
                if f.endswith(".gguf") and not f.endswith(".part")
            )
            if ggufs:
                return os.path.join(models_dir, ggufs[0])
        except Exception:
            pass
    return preferred


def _derive_model_label(model_path: str) -> str:
    explicit = os.getenv("LOCAL_AI_MODEL_LABEL", "").strip()
    if explicit:
        return explicit
    fname = os.path.basename(model_path or "").lower()
    if "gemma-4-e4b" in fname:
        return "Gemma 4 E4B · Local GPU"
    if "gemma-4-e2b" in fname or "gemma4-e2b" in fname:
        return "Gemma 4 E2B · Local GPU"
    if "gemma-4" in fname:
        return "Gemma 4 · Local GPU"
    if "gemma-3-4b" in fname:
        return "Gemma 3 4B · Local GPU"
    if "qwen3.5-4b" in fname:
        return "Qwen 3.5 4B · Local GPU"
    if "qwen3-4b" in fname:
        return "Qwen 3 4B · Local GPU"
    return "Gemma 4 E2B · Local GPU"


LOCAL_AI_MODEL_PATH = _resolve_default_model_path()
LOCAL_AI_PORT = int(os.getenv("LOCAL_AI_PORT", "8081"))
LOCAL_AI_CTX_SIZE = max(512, int(os.getenv("LOCAL_AI_CTX_SIZE", "2048")))
LOCAL_AI_BASE_URL = os.getenv("LOCAL_AI_BASE_URL", f"http://127.0.0.1:{LOCAL_AI_PORT}/v1").rstrip("/")
LOCAL_AI_HEALTH_URL = LOCAL_AI_BASE_URL[:-3] + "/health" if LOCAL_AI_BASE_URL.endswith("/v1") else f"{LOCAL_AI_BASE_URL}/health"
LOCAL_AI_MODEL_LABEL = _derive_model_label(LOCAL_AI_MODEL_PATH)
LOCAL_AI_MAX_CONCURRENCY = max(1, int(os.getenv("LOCAL_AI_MAX_CONCURRENCY", "1")))
LOCAL_AI_QUEUE_TIMEOUT_SECS = float(os.getenv("LOCAL_AI_QUEUE_TIMEOUT_SECS", "18.0"))
LOCAL_AI_REQUEST_TIMEOUT_SECS = float(os.getenv("LOCAL_AI_REQUEST_TIMEOUT_SECS", "35.0"))

_CF_DEFAULT_MODEL = "@cf/google/gemma-4-26b-a4b-it"
_CF_FALLBACK_MODELS = (
    "@cf/qwen/qwen3-30b-a3b-fp8",
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "@cf/meta/llama-3.1-8b-instruct-fast",
)

_HTTP_CLIENT_LOCK = threading.Lock()
_SHARED_HTTP_CLIENT: Optional[httpx.Client] = None
_AI_BG_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="ai_bg_io")
_HEALTH_CACHE_LOCK = threading.Lock()
_HEALTH_CACHE_VAL: Tuple[float, str, Dict[str, Any]] = (0.0, "", {})


@contextlib.contextmanager
def _http_client_session(timeout: Any) -> Iterator[httpx.Client]:
    """Reuses a persistent keep-alive HTTP connection pool in runtime, while honoring mocked httpx.Client in tests."""
    global _SHARED_HTTP_CLIENT
    if hasattr(httpx.Client, "_mock_name"):
        with httpx.Client(timeout=timeout) as mocked_client:
            yield mocked_client
        return
    with _HTTP_CLIENT_LOCK:
        if _SHARED_HTTP_CLIENT is None or _SHARED_HTTP_CLIENT.is_closed:
            _SHARED_HTTP_CLIENT = httpx.Client(
                limits=httpx.Limits(max_keepalive_connections=6, max_connections=12, keepalive_expiry=45.0),
                timeout=timeout,
            )
        client = _SHARED_HTTP_CLIENT
    yield client


_THINK_BLOCK_RE = re.compile(r"<\|think\|>.*?<\|/think\|>|<think>.*?</think>", flags=re.IGNORECASE | re.DOTALL)


def _strip_thinking_blocks(text: str) -> str:
    """Removes any hidden reasoning/thinking block emitted by Gemma 4 or Qwen 3/3.5 models."""
    raw = str(text or "")
    if "<think" not in raw.lower() and "<|think|>" not in raw.lower():
        return raw.strip()
    cleaned = _THINK_BLOCK_RE.sub("", raw)
    cleaned = re.sub(r"<\|?thought\|?>", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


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
            sync=True,
        )
        with _TUNNEL_MEM_LOCK:
            global _TUNNEL_MEM_VAL
            _TUNNEL_MEM_VAL = (time.time(), clean_url, raw_key)
        return True
    except Exception:
        return False


def _get_published_tunnel_info(ttl_secs: float = 300.0) -> Tuple[str, str]:
    """Fetches (base_url, decrypted_api_key) from Supabase with an in-memory TTL (negative results cached too)."""
    global _TUNNEL_MEM_VAL
    now = time.time()
    with _TUNNEL_MEM_LOCK:
        ts, cached_url, cached_key = _TUNNEL_MEM_VAL
        if (now - ts) < ttl_secs:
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
    with _TUNNEL_MEM_LOCK:
        _TUNNEL_MEM_VAL = (now, "", "")
    return "", ""


def _get_published_tunnel_url(ttl_secs: float = 300.0) -> str:
    """Fetches the latest auto-published tunnel URL from Supabase with an in-memory TTL."""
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
    model = _get_ai_setting("CLOUDFLARE_AI_MODEL", _CF_DEFAULT_MODEL)
    return acct, tok, model


def _format_cf_engine_label(model_id: str) -> str:
    low = (model_id or "").lower()
    if "gemma-4" in low:
        return "Cloudflare Workers AI (Gemma 4 26B)"
    if "qwen3" in low:
        return "Cloudflare Workers AI (Qwen3 30B)"
    if "llama-3.3-70b" in low:
        return "Cloudflare Workers AI (Llama 3.3 70B)"
    if "llama-3.1-8b" in low:
        return "Cloudflare Workers AI (Llama 3.1 8B)"
    return "Cloudflare Workers AI (Free)"


def _is_cf_ai_configured() -> bool:
    acct, tok, _ = _get_cf_ai_config()
    return bool(acct and tok)


def _call_cf_workers_ai(
    messages: List[Dict[str, str]],
    max_tokens: int = 260,
    temperature: float = 0.15,
) -> Dict[str, Any]:
    """Tier-2 free cloud fallback via Cloudflare Workers AI (Gemma 4 26B primary, Qwen3/Llama failover)."""
    acct, tok, primary_model = _get_cf_ai_config()
    if not acct or not tok:
        return {"ok": False, "error": "cf_ai_not_configured"}
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/v1/chat/completions"
    t0 = time.perf_counter()

    candidates: List[str] = []
    for m_id in (primary_model, *_CF_FALLBACK_MODELS):
        if m_id and m_id not in candidates:
            candidates.append(m_id)

    last_err = "cf_unavailable"
    req_timeout = httpx.Timeout(30.0, connect=6.0)
    try:
        with _http_client_session(req_timeout) as client:
            for model_id in candidates:
                body: Dict[str, Any] = {
                    "model": model_id,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "stream": False,
                }
                if "gemma-4" in model_id or "qwen3" in model_id:
                    body["chat_template_kwargs"] = {"enable_thinking": False}
                try:
                    resp = client.post(
                        url,
                        json=body,
                        headers={"Authorization": f"Bearer {tok}"},
                        timeout=req_timeout,
                    )
                    if resp.status_code in (400, 404, 422):
                        last_err = f"cf_HTTP_{resp.status_code}_{model_id}"
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    choices = data.get("choices") or []
                    raw_txt = str(((choices[0].get("message") or {}).get("content") if choices else "") or "")
                    text = _strip_thinking_blocks(raw_txt)
                    usage = data.get("usage") or {}
                    if not text:
                        last_err = "cf_empty_response"
                        continue
                    return {
                        "ok": True,
                        "text": text,
                        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                        "completion_tokens": int(usage.get("completion_tokens") or 0),
                        "latency_ms": int((time.perf_counter() - t0) * 1000),
                        "engine_label": _format_cf_engine_label(model_id),
                        "tier": "cloudflare_ai",
                    }
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code if exc.response is not None else 0
                    last_err = f"cf_HTTP_{code}"
                    if code in (400, 404, 422):
                        continue
                    break
                except Exception as exc:
                    last_err = f"cf_{type(exc).__name__}: {exc}"
                    break
        return {"ok": False, "error": last_err}
    except Exception as exc:
        return {"ok": False, "error": f"cf_{type(exc).__name__}: {exc}"}


def _stream_cf_qa_answer(
    messages: List[Dict[str, str]],
    max_tokens: int = 560,
    temperature: float = 0.2,
    user: Optional[Dict[str, Any]] = None,
    feature: str = "qa",
    set_meta: Optional[Any] = None,
    status: Optional[Dict[str, Any]] = None,
    badge_reason: str = "while Local GPU is offline",
) -> Generator[str, None, None]:
    """Streams a Tier-2 Cloudflare Workers AI answer token-by-token via SSE with model failover.

    Yields answer deltas followed by a tier badge line; sets status["ok"]=True on success
    so callers can skip their deterministic fallback.
    """
    if status is not None:
        status["ok"] = False
    acct, tok, primary_model = _get_cf_ai_config()
    if not acct or not tok:
        return
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/v1/chat/completions"
    t0 = time.perf_counter()

    candidates: List[str] = []
    for m_id in (primary_model, *_CF_FALLBACK_MODELS):
        if m_id and m_id not in candidates:
            candidates.append(m_id)

    req_timeout = httpx.Timeout(60.0, connect=6.0)

    def _finalize_partial_success() -> None:
        if set_meta is not None:
            set_meta(cf_lbl, ok=True)
        _log_ai_usage(
            user,
            feature=feature,
            prompt_tokens=sum(len(m.get("content") or "") for m in messages) // 4,
            completion_tokens=max(1, out_chars // 4),
            latency_ms=int((time.perf_counter() - t0) * 1000),
            model_name=cf_lbl,
        )
        if status is not None:
            status["ok"] = True

    for model_id in candidates:
        body: Dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
        }
        if "gemma-4" in model_id or "qwen3" in model_id:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        out_chars = 0
        cf_lbl = _format_cf_engine_label(model_id)
        try:
            with _http_client_session(req_timeout) as client:
                with client.stream(
                    "POST",
                    url,
                    json=body,
                    headers={"Authorization": f"Bearer {tok}"},
                    timeout=req_timeout,
                ) as resp:
                    if resp.status_code in (400, 404, 422):
                        continue
                    resp.raise_for_status()
                    in_think_block = False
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
                            if not delta:
                                continue
                            low_d = delta.lower()
                            if "<think" in low_d or "<|think|>" in low_d:
                                in_think_block = True
                            if in_think_block:
                                if "</think" in low_d or "<|/think|>" in low_d:
                                    in_think_block = False
                                    delta = re.sub(r"^.*?</(?:think|\|think\|)>", "", delta, flags=re.IGNORECASE | re.DOTALL)
                                else:
                                    continue
                            if delta:
                                out_chars += len(delta)
                                yield delta
                        except Exception:
                            continue
            if out_chars <= 0:
                continue
            if set_meta is not None:
                set_meta(cf_lbl, ok=True)
            _log_ai_usage(
                user,
                feature=feature,
                prompt_tokens=sum(len(m.get("content") or "") for m in messages) // 4,
                completion_tokens=max(1, out_chars // 4),
                latency_ms=int((time.perf_counter() - t0) * 1000),
                model_name=cf_lbl,
            )
            if status is not None:
                status["ok"] = True
            yield f"\n\n*(Answered via **{format_honest_tier_badge(cf_lbl)}** {badge_reason}.)*"
            return
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code if exc.response is not None else 0
            if out_chars > 0:
                _finalize_partial_success()
                yield f"\n\n*(Answered via **{format_honest_tier_badge(cf_lbl)}** {badge_reason}.)*"
                return
            if code in (400, 404, 422):
                continue
            break
        except Exception:
            if out_chars > 0:
                _finalize_partial_success()
                yield f"\n\n*(Answered via **{format_honest_tier_badge(cf_lbl)}** {badge_reason}.)*"
                return
            break
    return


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
_CB_COOLDOWN_SECS = float(os.getenv("LOCAL_AI_CB_COOLDOWN_SECS", "90.0"))
_LAST_INTERACTIVE_AI_TS = 0.0
_REMOTE_DEAD_ORIGIN_STATUSES = frozenset({502, 503, 504, 521, 522, 523, 524, 530})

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


def _record_ai_failure(reason: str = "", immediate: bool = False) -> None:
    global _CB_CONSECUTIVE_FAILS, _CB_OPEN_UNTIL
    with _CB_LOCK:
        _CB_CONSECUTIVE_FAILS += 1
        if immediate or _CB_CONSECUTIVE_FAILS >= _CB_THRESHOLD:
            _CB_OPEN_UNTIL = time.time() + _CB_COOLDOWN_SECS
            logger.info(f"Local AI circuit breaker opened for {_CB_COOLDOWN_SECS}s ({reason})")


def check_local_ai_server_health(
    timeout: float = 1.5,
    ttl_secs: float = 12.0,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Probes the local or tunneled Vulkan llama-server health endpoint (with short 12s TTL cache)."""
    global _HEALTH_CACHE_VAL
    base_url = _get_local_ai_base_url()
    health_url = _get_local_ai_health_url()
    remote = is_local_ai_remote(base_url)
    is_mocked = hasattr(httpx.Client, "_mock_name")
    if not force_refresh and not is_mocked and ttl_secs > 0:
        now_m = time.monotonic()
        with _HEALTH_CACHE_LOCK:
            ts, cached_u, cached_info = _HEALTH_CACHE_VAL
            if cached_info and cached_u == base_url and (now_m - ts) < ttl_secs:
                return dict(cached_info)

    bin_ready = os.path.isfile(LOCAL_AI_BIN) and os.access(LOCAL_AI_BIN, os.X_OK)
    model_size_bytes = os.path.getsize(LOCAL_AI_MODEL_PATH) if os.path.isfile(LOCAL_AI_MODEL_PATH) else 0
    model_ready = model_size_bytes > 100_000_000
    info: Dict[str, Any] = {
        "online": False,
        "status": "offline",
        "model": LOCAL_AI_MODEL_LABEL,
        "model_file": os.path.basename(LOCAL_AI_MODEL_PATH),
        "model_size_gb": round(model_size_bytes / (1024 ** 3), 2) if model_size_bytes else 0.0,
        "ctx_size": LOCAL_AI_CTX_SIZE,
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
        req_timeout = httpx.Timeout(timeout, connect=min(timeout, 2.0))
        with _http_client_session(req_timeout) as client:
            resp = client.get(health_url, headers=_ai_request_headers(), timeout=req_timeout)
            if resp.status_code == 200:
                payload = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
                st_str = str(payload.get("status") or "ok").lower()
                info["online"] = st_str in ("ok", "healthy")
                info["status"] = "online" if info["online"] else st_str
                if info["online"]:
                    _record_ai_success()
            elif resp.status_code == 503:
                info["status"] = "loading_model"
    except Exception:
        pass
    if not is_mocked and info.get("status") != "loading_model":
        with _HEALTH_CACHE_LOCK:
            _HEALTH_CACHE_VAL = (time.monotonic(), base_url, dict(info))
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
                "-c", str(LOCAL_AI_CTX_SIZE),
                "-np", str(LOCAL_AI_MAX_CONCURRENCY),
                "--reasoning", "off",
                "--reasoning-budget", "0",
                "-t", "4",
                "-tb", "6",
                "--spec-type", "ngram-simple",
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


def _format_cached_engine_label(raw_label: Any) -> str:
    base = str(raw_label or "").strip()
    if base.endswith("(Cached)"):
        base = base[: -len("(Cached)")].strip()
    return f"{base or LOCAL_AI_MODEL_LABEL} (Cached)"


def _resolve_engine_label(res: Optional[Dict[str, Any]]) -> str:
    lbl = str((res or {}).get("engine_label") or "").strip()
    return lbl or LOCAL_AI_MODEL_LABEL


def _normalize_ai_english_text(text: str, preserve_lines: bool = False) -> str:
    raw = str(text or "")
    if not raw.strip():
        return ""
    try:
        from nepal_summarizer import normalize_english_proper_nouns
    except Exception:
        return raw.strip()
    if not preserve_lines:
        return normalize_english_proper_nouns(raw)
    paras = re.split(r"\n\s*\n", raw)
    norm_paras: List[str] = []
    for p in paras:
        lines = [normalize_english_proper_nouns(ln) for ln in p.splitlines()]
        joined = "\n".join(ln for ln in lines if ln != "")
        if joined:
            norm_paras.append(joined)
    return "\n\n".join(norm_paras).strip()


def _pre_normalize_devanagari(text: str, source_lang: str = "ne") -> str:
    raw = str(text or "").strip()
    if not raw or source_lang == "hi":
        return raw
    try:
        from nepal_summarizer import _normalize_devanagari_before_translation
        return _normalize_devanagari_before_translation(raw)
    except Exception:
        return raw


def detect_engine_tier(engine_label: str) -> int:
    """Returns 1 (Local GPU), 2 (Cloudflare AI / Neural MT), 3 (Deterministic NLP), or 0 (Unknown/Empty)."""
    low = str(engine_label or "").strip().lower()
    if not low:
        return 0
    if low.startswith("tier 1"):
        return 1
    if low.startswith("tier 2"):
        return 2
    if low.startswith("tier 3"):
        return 3
    if "cloudflare" in low or "google translate" in low or "indictrans2" in low or "nllb" in low:
        return 2
    if "gemma" in low or "local gpu" in low or "qwen" in low or "llama" in low:
        return 1
    return 3


def format_honest_tier_badge(
    engine_label: str = "",
    ai_powered: Optional[bool] = None,
    default_tier3_label: str = "",
) -> str:
    """Formats an honest, explicit tier badge (Tier 1 / Tier 2 / Tier 3 / Tier 1+2 / Tier 2+3) for UI & exports."""
    raw = str(engine_label or "").strip()
    if not raw:
        if default_tier3_label:
            d_clean = str(default_tier3_label).strip()
            return d_clean if d_clean.lower().startswith("tier ") else f"Tier 3 · {d_clean}"
        return ""
    low = raw.lower()
    if low.startswith("tier "):
        return raw
    if "mt fallback" in low and ("gemma" in low or "local gpu" in low or "qwen" in low):
        return f"Tier 1+2 · {raw}"
    if "cloudflare" in low:
        return f"Tier 2 · {raw}"
    if "gemma" in low or "local gpu" in low or "qwen" in low:
        return f"Tier 1 · {raw}"
    if any(k in low for k in ("google translate", "indictrans2", "nllb")):
        if "lexrank" in low:
            return f"Tier 2+3 · {raw}"
        return f"Tier 2 · {raw}"
    return f"Tier 3 · {raw}"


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


def _save_cached_response(
    cache_key: str,
    feature: str,
    item_id: str,
    payload: Dict[str, Any],
    model_name: str = "",
    sync: bool = False,
) -> None:
    eff_model = str(model_name or payload.get("engine_label") or LOCAL_AI_MODEL_LABEL).strip()
    stored_payload = dict(payload)
    if eff_model and "engine_label" not in stored_payload:
        stored_payload["engine_label"] = eff_model
    with _L1_CACHE_LOCK:
        _L1_CACHE[cache_key] = dict(stored_payload)
        while len(_L1_CACHE) > _L1_CACHE_MAX:
            _L1_CACHE.popitem(last=False)

    def _write_db() -> None:
        try:
            from nepal_news_store import esc_sql, query_supabase
            json_str = json.dumps(stored_payload, ensure_ascii=False)
            query_supabase(
                f"""
                INSERT INTO ai_response_cache (cache_key, feature, item_id, model_name, response_json, created_at)
                VALUES (
                    {esc_sql(cache_key)},
                    {esc_sql(feature)},
                    {esc_sql((item_id or '')[:120])},
                    {esc_sql(eff_model)},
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

    try:
        from nepal_news_store import query_supabase as _qs_check
        if sync or hasattr(_qs_check, "_mock_name"):
            _write_db()
        else:
            _AI_BG_EXECUTOR.submit(_write_db)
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
    model_name: str = "",
) -> None:
    eff_model = str(model_name or LOCAL_AI_MODEL_LABEL).strip()
    uid = int((user or {}).get("id") or 0)
    uname = str((user or {}).get("username") or "system")[:80]
    uid_sql = str(uid) if uid > 0 else "NULL"

    if uid > 0 and not cached_hit and not fallback_used:
        try:
            from auth_store import increment_cached_user_ai_calls
            increment_cached_user_ai_calls(uid)
        except Exception:
            pass

    def _write_log() -> None:
        try:
            from nepal_news_store import esc_sql, query_supabase
            query_supabase(
                f"""
                INSERT INTO ai_usage_log (
                    user_id, username, feature, model_name, prompt_tokens, completion_tokens,
                    latency_ms, cached_hit, fallback_used, created_at
                ) VALUES (
                    {uid_sql},
                    {esc_sql(uname)},
                    {esc_sql(feature)},
                    {esc_sql(eff_model)},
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

    try:
        from nepal_news_store import query_supabase as _qs_check
        if hasattr(_qs_check, "_mock_name"):
            _write_log()
        else:
            _AI_BG_EXECUTOR.submit(_write_log)
    except Exception:
        pass


_LEARNING_TABLES_ENSURED = False
_EDIT_HINTS_LOCK = threading.Lock()
_EDIT_HINTS_CACHE: Dict[str, Tuple[float, str]] = {}


def _ensure_learning_tables() -> None:
    global _LEARNING_TABLES_ENSURED
    if _LEARNING_TABLES_ENSURED:
        return
    try:
        from nepal_news_store import query_supabase
        if hasattr(query_supabase, "_mock_name"):
            return
        query_supabase(
            """
            CREATE TABLE IF NOT EXISTS ai_edit_feedback (
                id BIGSERIAL PRIMARY KEY,
                feature TEXT NOT NULL,
                item_id TEXT NOT NULL DEFAULT '',
                source_title TEXT NOT NULL DEFAULT '',
                original_text TEXT NOT NULL DEFAULT '',
                edited_text TEXT NOT NULL DEFAULT '',
                edited_headline TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_ai_edit_feedback_feat_created
                ON ai_edit_feedback (feature, created_at DESC);
            CREATE TABLE IF NOT EXISTS ai_category_audit_log (
                id BIGSERIAL PRIMARY KEY,
                canonical_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                rule_category TEXT NOT NULL DEFAULT '',
                ai_category TEXT NOT NULL DEFAULT '',
                model_name TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_ai_category_audit_created
                ON ai_category_audit_log (created_at DESC);
            """
        )
        _LEARNING_TABLES_ENSURED = True
    except Exception:
        pass


def get_recent_edit_learning_hints(feature: str = "brief", limit: int = 2) -> str:
    """Returns concise house-style few-shot examples from recent user edits (120s TTL)."""
    try:
        from nepal_news_store import esc_sql, query_supabase
        if hasattr(query_supabase, "_mock_name"):
            return ""
    except Exception:
        return ""
    now_m = time.monotonic()
    with _EDIT_HINTS_LOCK:
        cached = _EDIT_HINTS_CACHE.get(feature)
        if cached and (now_m - cached[0]) < 120.0:
            return cached[1]
    hint_block = ""
    try:
        _ensure_learning_tables()
        from nepal_news_store import esc_sql, query_supabase
        rows = query_supabase(
            f"""
            SELECT source_title, edited_headline, edited_text
            FROM ai_edit_feedback
            WHERE feature = {esc_sql(feature)}
              AND LENGTH(TRIM(edited_text)) >= 20
            ORDER BY created_at DESC
            LIMIT {max(1, min(3, int(limit or 2)))};
            """
        ) or []
        if rows:
            parts = []
            for r in rows:
                st_t = re.sub(r"\s+", " ", str(r.get("source_title") or "")).strip()[:90]
                ed_h = re.sub(r"\s+", " ", str(r.get("edited_headline") or "")).strip()[:90]
                ed_t = re.sub(r"\s+", " ", str(r.get("edited_text") or "")).strip()[:200]
                if ed_h:
                    parts.append(f"- Source: {st_t} -> Approved: {ed_h} | {ed_t}")
                else:
                    parts.append(f"- Source: {st_t} -> Approved: {ed_t}")
            if parts:
                hint_block = "\nHouse Style Examples (match this concise editorial tone & proper nouns):\n" + "\n".join(parts)
    except Exception:
        hint_block = ""
    with _EDIT_HINTS_LOCK:
        _EDIT_HINTS_CACHE[feature] = (now_m, hint_block)
    return hint_block


def record_user_edit_feedback(
    feature: str,
    item_id: str,
    source_title: str,
    original_text: str,
    edited_text: str,
    edited_headline: str = "",
    user: Optional[Dict[str, Any]] = None,
) -> None:
    """Persists user-edited Brief/Translation as ground truth and updates cached AI output for future users."""
    clean_ed = (edited_text or "").strip()
    clean_hl = (edited_headline or "").strip()
    if not clean_ed and not clean_hl:
        return
    with _EDIT_HINTS_LOCK:
        _EDIT_HINTS_CACHE.pop(feature, None)
    uname = str((user or {}).get("username") or "editor")[:80]

    def _persist() -> None:
        try:
            _ensure_learning_tables()
            from nepal_news_store import esc_sql, query_supabase
            query_supabase(
                f"""
                INSERT INTO ai_edit_feedback (
                    feature, item_id, source_title, original_text, edited_text, edited_headline, username
                ) VALUES (
                    {esc_sql(feature[:40])},
                    {esc_sql((item_id or '')[:120])},
                    {esc_sql((source_title or '')[:240])},
                    {esc_sql((original_text or '')[:1200])},
                    {esc_sql(clean_ed[:1200])},
                    {esc_sql(clean_hl[:240])},
                    {esc_sql(uname)}
                );
                """
            )
            if item_id:
                rows = query_supabase(
                    f"SELECT cache_key, response_json FROM ai_response_cache WHERE item_id = {esc_sql(item_id[:120])} ORDER BY created_at DESC LIMIT 3;"
                ) or []
                for r in rows:
                    ckey = str(r.get("cache_key") or "")
                    raw = r.get("response_json")
                    val = json.loads(raw) if isinstance(raw, str) else raw
                    if not isinstance(val, dict) or not ckey:
                        continue
                    if feature == "brief" and ckey.startswith("brief_v1:"):
                        if clean_hl:
                            val["headline_english"] = clean_hl
                        if clean_ed:
                            val["brief"] = clean_ed
                        val["engine_label"] = "User-Approved Editorial"
                    elif feature == "social" and ckey.startswith("social_tr_v1:") and clean_ed:
                        val["content"] = clean_ed
                        val["engine_label"] = "User-Approved Editorial"
                    elif feature == "fulltext" and ckey.startswith("fulltext_tr_v1:"):
                        if clean_hl:
                            val["translated_title"] = clean_hl
                        if clean_ed:
                            val["translated_text"] = clean_ed
                        val["engine_label"] = "User-Approved Editorial"
                    else:
                        continue
                    with _L1_CACHE_LOCK:
                        _L1_CACHE[ckey] = dict(val)
                    query_supabase(
                        f"UPDATE ai_response_cache SET response_json = {esc_sql(json.dumps(val, ensure_ascii=False))}::jsonb, created_at = NOW() WHERE cache_key = {esc_sql(ckey)};"
                    )
        except Exception:
            pass

    try:
        from nepal_news_store import query_supabase as _qs_chk
        if hasattr(_qs_chk, "_mock_name"):
            _persist()
        else:
            _AI_BG_EXECUTOR.submit(_persist)
    except Exception:
        pass


def record_category_audit_diff(
    canonical_id: str,
    title: str,
    source: str,
    rule_category: str,
    ai_category: str,
    model_name: str = "",
) -> None:
    """Logs Stage-1 rule vs Stage-2 AI category disagreements for automated rule improvement."""
    def _write() -> None:
        try:
            _ensure_learning_tables()
            from nepal_news_store import esc_sql, query_supabase
            query_supabase(
                f"""
                INSERT INTO ai_category_audit_log (canonical_id, title, source, rule_category, ai_category, model_name)
                VALUES (
                    {esc_sql((canonical_id or '')[:120])},
                    {esc_sql((title or '')[:240])},
                    {esc_sql((source or '')[:80])},
                    {esc_sql((rule_category or '')[:80])},
                    {esc_sql((ai_category or '')[:80])},
                    {esc_sql((model_name or LOCAL_AI_MODEL_LABEL)[:80])}
                );
                """
            )
        except Exception:
            pass

    try:
        from nepal_news_store import query_supabase as _qs_chk
        if hasattr(_qs_chk, "_mock_name"):
            _write()
        else:
            _AI_BG_EXECUTOR.submit(_write)
    except Exception:
        pass


def analyze_category_rule_improvements(limit: int = 30) -> Dict[str, Any]:
    """Asks Gemma to analyze recent Stage-1 vs Stage-2 category mismatches and suggest keyword rules."""
    try:
        _ensure_learning_tables()
        from nepal_news_store import query_supabase
        rows = query_supabase(
            f"""
            SELECT title, source, rule_category, ai_category
            FROM ai_category_audit_log
            ORDER BY created_at DESC
            LIMIT {max(5, min(50, int(limit or 30)))};
            """
        ) or []
    except Exception as exc:
        return {"ok": False, "error": str(exc), "suggestions": "", "count": 0}
    if not rows:
        return {"ok": True, "count": 0, "suggestions": "No Stage-1 vs Stage-2 category disagreements logged yet."}

    sample_lines = [
        f"- [{r.get('source', '')}] \"{str(r.get('title') or '')[:110]}\" | Rule: {r.get('rule_category')} -> AI: {r.get('ai_category')}"
        for r in rows[:25]
    ]
    res = _call_local_chat_completion(
        [
            {
                "role": "system",
                "content": (
                    "You are tuning deterministic keyword rules for a Nepal news classifier. "
                    "Given headlines where the Rule category differed from the AI category, "
                    "propose 3-5 concise, actionable keyword/exclusion additions (in Nepali & English) "
                    "to fix the recurring mismatches."
                ),
            },
            {"role": "user", "content": "\n".join(sample_lines)},
        ],
        max_tokens=320,
        temperature=0.15,
        interactive=True,
    )
    if not res.get("ok") or not res.get("text"):
        return {"ok": False, "count": len(rows), "error": str(res.get("error") or "ai_unavailable"), "suggestions": ""}
    return {
        "ok": True,
        "count": len(rows),
        "suggestions": res["text"].strip(),
        "engine_label": _resolve_engine_label(res),
    }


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
    remote = is_local_ai_remote()
    req_timeout = httpx.Timeout(LOCAL_AI_REQUEST_TIMEOUT_SECS, connect=(4.0 if remote else 10.0))
    try:
        body = {
            "model": "local-gpu-model",
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": 0.9,
            "repeat_penalty": 1.05,
            "chat_template_kwargs": {"enable_thinking": False},
            "stream": False,
        }
        with _http_client_session(req_timeout) as client:
            resp = client.post(
                f"{_get_local_ai_base_url()}/chat/completions",
                json=body,
                headers=_ai_request_headers(),
                timeout=req_timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        choices = data.get("choices") or []
        raw_txt = str(((choices[0].get("message") or {}).get("content") if choices else "") or "")
        text = _strip_thinking_blocks(raw_txt)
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
            "engine_label": LOCAL_AI_MODEL_LABEL,
            "tier": "local_gpu",
        }
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response is not None else 0
        _record_ai_failure(f"HTTP_{code}", immediate=(remote and code in _REMOTE_DEAD_ORIGIN_STATUSES))
        if interactive and _is_cf_ai_configured():
            cf_res = _call_cf_workers_ai(messages, max_tokens=max_tokens, temperature=temperature)
            if cf_res.get("ok"):
                return cf_res
        return {"ok": False, "error": f"HTTPStatusError: HTTP {code}"}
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


def _compact_brief_source_text(raw_title: str, source_text: str) -> str:
    """Compacts long scraped article text to salient facts (~1,150 chars) to slash GPU prefill latency."""
    cleaned = re.sub(r"\s+", " ", (source_text or raw_title or "")).strip()
    if len(cleaned) <= 1150:
        return cleaned
    if _has_devanagari(cleaned):
        try:
            from nepal_summarizer import _extract_native_salient_sentences
            salient = _extract_native_salient_sentences(raw_title, source_text, max_sentences=5, max_chars=1150)
            if salient and len(salient) >= 120:
                return salient[:1150]
        except Exception:
            pass
    # For English or fallback: snap at sentence boundary around ~1,200 chars
    clipped = cleaned[:1250]
    m_end = max(clipped.rfind(". "), clipped.rfind("। "))
    if m_end >= 450:
        return clipped[: m_end + 1].strip()
    return clipped


def generate_ai_news_brief(
    raw_title: str,
    source_text: str,
    existing_en_headline: str = "",
    source_name: str = "",
    item_id: str = "",
    user: Optional[Dict[str, Any]] = None,
    interactive: bool = True,
) -> Dict[str, Any]:
    """
    Generates an abstractive 2-sentence English news brief (+ headline if missing) on the local GPU
    if `user` has AI access. Returns `{"ok": False, "fallback": True, ...}` whenever disabled, over limit,
    or offline so `nepal_summarizer` falls back deterministically to LexRank.
    """
    access = check_user_ai_access(user, feature="brief")
    if not access["allowed"]:
        return {"ok": False, "fallback": True, "reason": access["reason"]}

    scoped_text = _compact_brief_source_text(raw_title, source_text)
    clean_raw_title = re.sub(r"\s+", " ", (raw_title or "")).strip()
    if not scoped_text and not clean_raw_title:
        return {"ok": False, "fallback": True, "reason": "empty_input"}

    clean_existing_hl = re.sub(r"\s+", " ", (existing_en_headline or "")).strip()
    if _has_devanagari(clean_existing_hl):
        clean_existing_hl = ""
    reuse_headline = bool(len(clean_existing_hl) >= 12)

    ckey = _make_cache_key("brief_v1", item_id or clean_raw_title[:60], f"{clean_raw_title}|{scoped_text[:800]}")
    cached = _get_cached_response(ckey)
    if cached and cached.get("headline_english") and cached.get("brief"):
        _log_ai_usage(user, feature="brief", cached_hit=True, model_name=str(cached.get("engine_label") or LOCAL_AI_MODEL_LABEL))
        return {
            "ok": True,
            "cached": True,
            "headline_english": _normalize_ai_english_text(str(cached["headline_english"]).strip()),
            "brief": _normalize_ai_english_text(str(cached["brief"]).strip()),
            "engine_label": _format_cached_engine_label(cached.get("engine_label")),
        }

    house_hints = get_recent_edit_learning_hints("brief", limit=2)
    if reuse_headline:
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a senior Nepal geopolitical news editor. Given a news headline and article text "
                    "(in Nepali, Hindi, or English), return ONLY valid JSON with key "
                    "\"brief\" (exact 2-sentence executive summary in clear English, max 420 characters, "
                    "preserving exact names, numbers, dates, and institutions without speculation or opinions)."
                    + house_hints
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Outlet: {source_name or 'News Portal'}\n"
                    f"English Headline: {clean_existing_hl}\n"
                    f"Article Text:\n{scoped_text}\n\n"
                    "Respond ONLY with JSON: {\"brief\": \"...\"}"
                ),
            },
        ]
        max_out_tokens = 165
    else:
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a senior Nepal geopolitical news editor. Given a news headline and article text "
                    "(in Nepali, Hindi, or English), return ONLY valid JSON with two keys: "
                    "\"headline_english\" (concise factual English headline, max 16 words) and "
                    "\"brief\" (exact 2-sentence executive summary in clear English, max 420 characters, "
                    "preserving exact names, numbers, dates, and institutions without speculation or opinions)."
                    + house_hints
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Outlet: {source_name or 'News Portal'}\n"
                    f"Original Headline: {clean_raw_title}\n"
                    + (f"Draft English Headline: {clean_existing_hl}\n" if clean_existing_hl else "")
                    + f"Article Text:\n{scoped_text}\n\n"
                    "Respond ONLY with JSON: {\"headline_english\": \"...\", \"brief\": \"...\"}"
                ),
            },
        ]
        max_out_tokens = 210

    res = _call_local_chat_completion(messages, max_tokens=max_out_tokens, temperature=0.1, interactive=interactive)
    if not res.get("ok"):
        _log_ai_usage(user, feature="brief", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    parsed = _parse_json_object(res["text"])
    hl_en = clean_existing_hl if reuse_headline else ""
    brief_txt = ""
    if parsed:
        if not hl_en:
            hl_en = re.sub(r"\s+", " ", str(parsed.get("headline_english") or "")).strip().strip("*\"'")
        brief_txt = re.sub(r"\s+", " ", str(parsed.get("brief") or "")).strip()
    else:
        lines = [ln.strip() for ln in res["text"].splitlines() if ln.strip()]
        if lines:
            brief_txt = re.sub(r"\s+", " ", " ".join(lines)).strip()[:450]
            hl_en = clean_existing_hl or clean_raw_title

    if not hl_en:
        hl_en = clean_existing_hl or clean_raw_title

    hl_en = _normalize_ai_english_text(hl_en)
    brief_txt = _normalize_ai_english_text(brief_txt)

    # Guardrail: reject output that still contains Devanagari or is trivially short
    if not brief_txt or len(brief_txt) < 35 or _has_devanagari(brief_txt) or _has_devanagari(hl_en):
        _log_ai_usage(
            user,
            feature="brief",
            prompt_tokens=res.get("prompt_tokens", 0),
            completion_tokens=res.get("completion_tokens", 0),
            latency_ms=res.get("latency_ms", 0),
            fallback_used=True,
            model_name=_resolve_engine_label(res),
        )
        return {"ok": False, "fallback": True, "reason": "validation_failed"}

    eng_lbl = _resolve_engine_label(res)
    payload = {"headline_english": hl_en, "brief": brief_txt, "engine_label": eng_lbl}
    _save_cached_response(ckey, feature="brief", item_id=item_id or clean_raw_title[:60], payload=payload)
    _log_ai_usage(
        user,
        feature="brief",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        cached_hit=False,
        fallback_used=False,
        model_name=eng_lbl,
    )
    return {
        "ok": True,
        "cached": False,
        "headline_english": hl_en,
        "brief": brief_txt,
        "engine_label": eng_lbl,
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
        _log_ai_usage(user, feature="social", cached_hit=True, model_name=str(cached.get("engine_label") or LOCAL_AI_MODEL_LABEL))
        return {
            "ok": True,
            "cached": True,
            "content": _normalize_ai_english_text(str(cached["content"]).strip(), preserve_lines=True),
            "engine_label": _format_cached_engine_label(cached.get("engine_label")),
        }

    prepped_src = _pre_normalize_devanagari(clean_src, source_lang="ne")
    social_hints = get_recent_edit_learning_hints("social", limit=2)
    messages = [
        {
            "role": "system",
            "content": (
                "Translate the following Nepali or Hindi social media post into natural, accurate English. "
                "Preserve political terminology, proper nouns (e.g. KP Sharma Oli, RSP, CPN-UML, CIAA, Balen), "
                "tone, and paragraph breaks. Output ONLY the translated English text with no commentary."
                + social_hints
            ),
        },
        {
            "role": "user",
            "content": (
                (f"Author: {author_name} ({role})\n" if author_name else "")
                + f"Post:\n{prepped_src[:1800]}"
            ),
        },
    ]
    res = _call_local_chat_completion(messages, max_tokens=320, temperature=0.1)
    if not res.get("ok"):
        _log_ai_usage(user, feature="social", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    tr_txt = _normalize_ai_english_text(res["text"].strip().strip("\""), preserve_lines=True)
    if not tr_txt or _has_devanagari(tr_txt):
        _log_ai_usage(user, feature="social", fallback_used=True, model_name=_resolve_engine_label(res))
        return {"ok": False, "fallback": True, "reason": "validation_failed"}

    eng_lbl = _resolve_engine_label(res)
    _save_cached_response(ckey, feature="social", item_id=item_id or author_name[:40], payload={"content": tr_txt, "engine_label": eng_lbl})
    _log_ai_usage(
        user,
        feature="social",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        model_name=eng_lbl,
    )
    return {
        "ok": True,
        "cached": False,
        "content": tr_txt,
        "engine_label": eng_lbl,
    }


_CHAT_THREADS_ENSURED = False


def _ensure_chat_threads_table() -> None:
    """Creates the ai_chat_threads table in Supabase if it does not exist yet."""
    global _CHAT_THREADS_ENSURED
    if _CHAT_THREADS_ENSURED:
        return
    try:
        from nepal_news_store import query_supabase
        if hasattr(query_supabase, "_mock_name"):
            return
        query_supabase(
            """
            CREATE TABLE IF NOT EXISTS ai_chat_threads (
                thread_id TEXT PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT 'New chat',
                messages_json TEXT NOT NULL DEFAULT '[]',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_ai_chat_threads_user_upd
                ON ai_chat_threads (username, updated_at DESC);
            """
        )
        _CHAT_THREADS_ENSURED = True
    except Exception:
        pass


def load_user_chat_threads(username: str, limit: int = 25) -> List[Dict[str, Any]]:
    """Loads persisted chat threads for `username` ordered newest-first."""
    uname = (username or "").strip().lower()
    if not uname:
        return []
    try:
        _ensure_chat_threads_table()
        from nepal_news_store import esc_sql, query_supabase
        if hasattr(query_supabase, "_mock_name"):
            return []
        rows = query_supabase(
            f"""
            SELECT thread_id, title, messages_json,
                   TO_CHAR(updated_at AT TIME ZONE 'Asia/Kathmandu', 'YYYY-MM-DD') AS day_npt
            FROM ai_chat_threads
            WHERE LOWER(username) = {esc_sql(uname)}
            ORDER BY updated_at DESC
            LIMIT {int(limit)}
            """
        ) or []
        out: List[Dict[str, Any]] = []
        for r in rows:
            try:
                msgs = json.loads(r.get("messages_json") or "[]")
            except Exception:
                msgs = []
            if not isinstance(msgs, list):
                msgs = []
            out.append({
                "id": str(r.get("thread_id") or ""),
                "title": str(r.get("title") or "Chat"),
                "messages": msgs,
                "date": str(r.get("day_npt") or ""),
            })
        return out
    except Exception:
        return []


def save_user_chat_thread(
    thread_id: str,
    username: str,
    title: str,
    messages: List[Dict[str, Any]],
) -> bool:
    """Upserts a conversation thread into Supabase `ai_chat_threads`."""
    tid = (thread_id or "").strip()
    uname = (username or "").strip().lower()
    if not tid or not uname or not messages:
        return False
    try:
        _ensure_chat_threads_table()
        from nepal_news_store import esc_sql, query_supabase
        if hasattr(query_supabase, "_mock_name"):
            return False
        # Trim bulky full_content fields in archived sources before JSON serialization
        compact_msgs: List[Dict[str, Any]] = []
        for m in messages:
            cm = {
                "role": m.get("role", "user"),
                "content": str(m.get("content") or ""),
            }
            if m.get("tier_badge"):
                cm["tier_badge"] = str(m["tier_badge"])
            if m.get("sources"):
                cm["sources"] = [
                    {
                        "headline_en": s.get("headline_en") or "",
                        "title": s.get("title") or "",
                        "link": s.get("link") or "",
                        "source": s.get("source") or "",
                        "stream": s.get("stream") or "",
                        "sentiment": s.get("sentiment") or "Neutral",
                    }
                    for s in (m.get("sources") or [])[:12]
                ]
            compact_msgs.append(cm)
        msg_json = json.dumps(compact_msgs, ensure_ascii=False, default=str)
        query_supabase(
            f"""
            INSERT INTO ai_chat_threads (thread_id, username, title, messages_json, updated_at)
            VALUES ({esc_sql(tid)}, {esc_sql(uname)}, {esc_sql(title[:80])}, {esc_sql(msg_json)}, NOW())
            ON CONFLICT (thread_id) DO UPDATE SET
                title = EXCLUDED.title,
                messages_json = EXCLUDED.messages_json,
                updated_at = NOW();
            """
        )
        return True
    except Exception:
        return False


def _is_casual_greeting(text: str) -> bool:
    s = re.sub(r"[!?.🙏,]+", "", (text or "").strip().lower()).strip()
    return s in {
        "hi", "hello", "hey", "namaste", "namaskar",
        "good morning", "good afternoon", "good evening",
        "hi there", "hello there",
    }


def stream_deterministic_embassy_brief(
    question: str,
    context_items: List[Dict[str, Any]],
    snap: Optional[Dict[str, Any]] = None,
    timeframe_label: str = "",
    out_meta: Optional[Dict[str, Any]] = None,
) -> Generator[str, None, None]:
    """
    Zero-AI deterministic intelligence responder for the Indian Embassy Media & Social Media desk.
    Synthesizes quantitative metrics from `snap` and categorized evidence from `context_items`
    into a structured diplomatic SitRep, narrative divergence scan, or talking-points brief.
    """
    if isinstance(out_meta, dict):
        out_meta["ok"] = True
        out_meta["engine_label"] = "Deterministic Engine"
        out_meta["tier_number"] = 0
        out_meta["tier_badge"] = "Deterministic Intelligence Engine (No-AI Mode)"

    q_low = (question or "").lower()
    snap = snap or {}
    total_n = int(snap.get("total_count") or len(context_items))
    india_n = int(snap.get("india_count") or 0)
    china_n = int(snap.get("china_count") or 0)
    ext_n = int(snap.get("external_count") or 0)
    m_idx = int(snap.get("media_sentiment_index") or 0)
    s_idx = int(snap.get("social_sentiment_index") or 0)
    div = s_idx - m_idx
    alerts_n = int(snap.get("alert_count") or 0)
    themes = snap.get("theme_counts") or {}

    if _is_casual_greeting(question):
        yield (
            f"Namaste. I am ready to assist the **Media & Social Media Desk** across **{total_n:,} monitored items**"
            + (f" ({timeframe_label}).\n\n" if timeframe_label else ".\n\n")
            + "Ask me for a **Morning Digest**, **Evening Digest**, **News Trends**, **Social Media Trends**, **Press vs X Divergence**, or **talking points** on any topic."
        )
        return

    if any(k in q_low for k in ("rebut", "clarif", "hostile", "alert", "risk", "crisis")):
        skill_title = "Alert, Risk & Rebuttal Readiness Scan"
    elif any(k in q_low for k in ("talking point", "press note", "draft", "statement", "respond")):
        skill_title = "Diplomatic Talking Points & Response Frame"
    elif any(k in q_low for k in ("china", "bri", "beijing", "kerung", "pokhara")):
        skill_title = "India vs China / BRI Comparative Share of Voice"
    elif any(k in q_low for k in ("diverg", "social", "twitter", "x ", "tone", "sentiment")):
        skill_title = "Press vs Social Media Sentiment & Divergence"
    elif any(k in q_low for k in ("india", "border", "kalapani", "lipulekh", "hydropower", "arun")):
        skill_title = "India-in-Nepal & Bilateral Project Watch"
    else:
        skill_title = "First Secretary Morning Digest"

    lines: List[str] = [f"### {skill_title}"]
    if timeframe_label:
        lines.append(f"*Active Window: {timeframe_label} · Monitored Pool: {total_n:,} items*")

    if snap:
        div_lbl = (
            "Social more critical than press" if div <= -10
            else ("Social more positive than press" if div >= 10 else "Press and social broadly aligned")
        )
        lines.append(
            "\n**Quantitative Diplomatic Pulse**\n"
            f"- **Geopolitical Share:** India in Nepal `{india_n}` · China in Nepal `{china_n}` · Nepal-External `{ext_n}`\n"
            f"- **Tone & Divergence:** Media Index `{m_idx:+d}` vs Social Index `{s_idx:+d}` (*{div_lbl}*, Δ `{div:+d}`)\n"
            f"- **Alert / Critical Signals:** `{alerts_n}` flagged items across monitored streams"
        )
        if themes:
            top_th = ", ".join(f"{k} ({v})" for k, v in sorted(themes.items(), key=lambda x: -x[1])[:4])
            lines.append(f"- **Active Strategic Themes:** {top_th}")

    if not context_items:
        lines.append("\nNo matching items were found in the selected scope/window. Try widening the timeframe or switching to **All Streams**.")
        yield "\n".join(lines)
        return

    alert_items = [it for it in context_items if str(it.get("sentiment") or "").startswith("Alert") or str(it.get("sentiment") or "") == "Negative"]
    press_items = [it for it in context_items if it.get("stream") in ("Nepali Media", "Indian Press")]
    social_items = [it for it in context_items if it.get("stream") == "Social Media"]

    lines.append("\n**Key Evidence & Monitored Developments**")
    for idx, it in enumerate(context_items[:8], 1):
        stream_lbl = str(it.get("stream") or "News")
        src = str(it.get("source") or "Source")
        cat = str(it.get("category") or "")
        tone = str(it.get("sentiment") or "Neutral")
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:130]
        lines.append(f"- **[{idx}]** {hl} — *{src}* (`{stream_lbl}` · {cat} · `{tone}`)")

    lines.append("\n**Embassy Action & Talking-Point Frame**")
    if alert_items:
        lines.append(f"- **Watch / Rebuttal Trigger:** `{len(alert_items)}` of `{len(context_items[:8])}` matched items carry Negative/Alert tone — review top flagged links before deciding on a clarification.")
    else:
        lines.append("- **Tone Assessment:** No acute hostile spike detected in the matched sample; routine monitoring recommended.")
    lines.append(f"- **Channel Split:** `{len(press_items)}` mainstream press vs `{len(social_items)}` social media signals in top evidence.")
    lines.append("- **Recommended Next Step:** Open **Analysis** (rail toggle) for theme breakdown or **Export** to generate a formatted Word brief.")

    yield "\n".join(lines)


_SKILL_STOPWORDS = {
    "what", "when", "where", "which", "who", "whom", "whose", "why", "how",
    "the", "and", "for", "with", "from", "about", "into", "over", "this",
    "that", "these", "those", "have", "has", "had", "were", "was", "are",
    "will", "been", "being", "their", "there", "they", "them", "than", "then",
    "nepal", "nepali", "news", "today", "says", "said", "amid", "after",
    "before", "during", "under", "more", "most", "some", "also", "only",
    "सरकार", "नेपाल", "नेपाली", "भएको", "गरेको", "गर्न", "लागि", "रहेको",
    "पनि", "तथा", "माथि", "भन्दै", "अनुसार", "बारे", "आज", "यस्तो",
}


def _extract_topic_clusters(items: List[Dict[str, Any]], min_outlets: int = 2, top_n: int = 6) -> List[Tuple[str, int, List[Dict[str, Any]]]]:
    """Groups items by recurring headline tokens across distinct outlets/accounts."""
    tok_items: Dict[str, List[Dict[str, Any]]] = {}
    tok_sources: Dict[str, set] = {}
    for it in items:
        txt = str(it.get("headline_en") or it.get("title") or "").lower()
        src = str(it.get("source") or "")
        seen_in_item = set()
        for tok in re.findall(r"[\u0900-\u097Fa-z]{4,}", txt):
            if tok in _SKILL_STOPWORDS or tok in seen_in_item:
                continue
            seen_in_item.add(tok)
            tok_items.setdefault(tok, []).append(it)
            tok_sources.setdefault(tok, set()).add(src)
    ranked = [
        (tok, len(tok_sources[tok]), tok_items[tok])
        for tok in tok_items
        if len(tok_sources[tok]) >= min_outlets
    ]
    ranked.sort(key=lambda x: (-x[1], -len(x[2]), x[0]))
    return ranked[:top_n]


def _build_skill_bundle(
    skill_id: str,
    pool_items: List[Dict[str, Any]],
    snap: Optional[Dict[str, Any]] = None,
    scope_label: str = "All Streams",
    timeframe_label: str = "",
) -> Tuple[str, str, List[Dict[str, Any]], str]:
    """
    Computes specialized quantitative + evidence intelligence for one of the 4 First Secretary skills:
    returns (system_prompt, user_context_prompt, selected_evidence_items, deterministic_markdown).
    """
    from collections import Counter
    from nepal_analytics import compute_net_sentiment_index, detect_geopolitical_themes

    snap = snap or {}
    items = list(pool_items or [])
    press_all = [r for r in items if not r.get("is_social")]
    social_all = [r for r in items if r.get("is_social")]

    if skill_id == "news_trends":
        work = press_all or items
        clusters = _extract_topic_clusters(work, min_outlets=2, top_n=6)
        outlet_cnt = Counter(str(r.get("source") or "Outlet") for r in work)
        cat_cnt = Counter(str(r.get("category") or "Other") for r in work)
        nep_n = sum(1 for r in work if r.get("stream") == "Nepali Media")
        ind_n = sum(1 for r in work if r.get("stream") == "Indian Press")
        tone_cnt = Counter(str(r.get("sentiment") or "Neutral") for r in work)
        press_idx = compute_net_sentiment_index(dict(tone_cnt))

        # Select representative items from top clusters first, then latest breaking press
        selected: List[Dict[str, Any]] = []
        seen_links = set()
        for _tok, _sc, cl_items in clusters:
            for it in cl_items[:2]:
                lk = it.get("link") or it.get("title")
                if lk not in seen_links:
                    seen_links.add(lk)
                    selected.append(it)
                if len(selected) >= 10:
                    break
            if len(selected) >= 10:
                break
        for it in work:
            if len(selected) >= 12:
                break
            lk = it.get("link") or it.get("title")
            if lk not in seen_links:
                seen_links.add(lk)
                selected.append(it)

        cluster_summary = ", ".join(f"{t} ({sc} outlets / {len(ci)} items)" for t, sc, ci in clusters) or "Scattered single-outlet items"
        outlet_summary = ", ".join(f"{k} ({v})" for k, v in outlet_cnt.most_common(6))
        cat_summary = ", ".join(f"{k}: {v}" for k, v in cat_cnt.most_common(5))

        det_lines = [
            f"### News Trends · {scope_label}",
            f"*Window: {timeframe_label or 'Active'} · Press Pool: {len(work):,} articles (Nepali Media `{nep_n}`, Indian Press `{ind_n}`) · Net Press Tone `{press_idx:+d}`*",
            "\n**Multi-Outlet Recurring Storylines**",
        ]
        if clusters:
            for tok, sc, ci in clusters[:5]:
                sample_hl = re.sub(r"\s+", " ", str(ci[0].get("headline_en") or ci[0].get("title") or "")).strip()[:100]
                det_lines.append(f"- **`{tok}`** — covered by **{sc} outlets** ({len(ci)} stories) · e.g. *{sample_hl}*")
        else:
            det_lines.append("- Coverage is fragmented across single outlets without a dominant multi-outlet cluster.")
        det_lines.append(f"\n**Most Active Outlets:** {outlet_summary or 'N/A'}")
        det_lines.append(f"**Category Mix:** {cat_summary or 'N/A'}")
        det_lines.append("\n**Top Press Headlines**")
        for i, it in enumerate(selected[:8], 1):
            hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:130]
            det_lines.append(f"- **[{i}]** {hl} — *{it.get('source', '')}* (`{it.get('stream', '')}` · `{it.get('sentiment', 'Neutral')}`)")

        sys_p = (
            "You are the Media Analyst advising the First Secretary (Press & Information) at the Indian Embassy in Kathmandu. "
            "Synthesize the top **News Trends** from the clustered press data below. Organize cleanly into:\n"
            "1) **Dominant Multi-Outlet Storylines** (cite [1], [2], etc.)\n"
            "2) **Nepali Media vs Indian Press Framing & Tone**\n"
            "3) **Editorial Angles to Watch Today**"
        )
        usr_ctx = (
            f"Scope: {scope_label} | Window: {timeframe_label} | Press Articles: {len(work)} (Nepali: {nep_n}, Indian: {ind_n}) | Net Tone: {press_idx:+d}\n"
            f"Recurring Clusters: {cluster_summary}\n"
            f"Top Outlets: {outlet_summary}\n"
            f"Categories: {cat_summary}"
        )
        return sys_p, usr_ctx, selected, "\n".join(det_lines)

    if skill_id == "social_trends":
        work = social_all or items
        tag_cnt: Counter = Counter()
        voice_cnt: Counter = Counter()
        voice_alerts: Counter = Counter()
        tone_cnt = Counter(str(r.get("sentiment") or "Neutral") for r in work)
        soc_idx = compute_net_sentiment_index(dict(tone_cnt))

        for r in work:
            src = str(r.get("source") or "Account")
            voice_cnt[src] += 1
            if str(r.get("sentiment") or "") in ("Alert / Critical", "Negative"):
                voice_alerts[src] += 1
            txt = str(r.get("summary") or r.get("title") or "")
            for tg in re.findall(r"(#[A-Za-z0-9_\u0900-\u097F]{2,}|@[A-Za-z0-9_]{2,})", txt):
                tag_cnt[tg.lower()] += 1

        clusters = _extract_topic_clusters(work, min_outlets=2, top_n=5)
        # Prioritize Alert/Negative & India-related social posts
        ranked_soc = sorted(
            work,
            key=lambda r: (
                0 if r.get("sentiment") == "Alert / Critical" else (1 if r.get("sentiment") == "Negative" else 2),
                0 if r.get("category") == "India in Nepal" else 1,
            ),
        )
        selected = ranked_soc[:12]

        tags_str = ", ".join(f"`{k}` ({v})" for k, v in tag_cnt.most_common(6)) or "No dominant hashtags detected"
        voices_str = ", ".join(
            f"{k} ({v} posts" + (f", {voice_alerts[k]} alert/neg" if voice_alerts[k] else "") + ")"
            for k, v in voice_cnt.most_common(6)
        ) or "N/A"
        cluster_str = ", ".join(f"{t} ({sc} voices)" for t, sc, _ in clusters) or "Scattered posts"

        det_lines = [
            f"### Social Media Trends · {scope_label}",
            f"*Window: {timeframe_label or 'Active'} · Social Posts: {len(work):,} · Social Sentiment Index `{soc_idx:+d}` · Alert `{tone_cnt.get('Alert / Critical', 0)}` / Neg `{tone_cnt.get('Negative', 0)}` / Pos `{tone_cnt.get('Positive', 0)}`*",
            f"\n**Trending Tags & Mentions:** {tags_str}",
            f"**Recurring Discussion Topics:** {cluster_str}",
            f"**Most Vocal Accounts:** {voices_str}",
            "\n**High-Signal Social Posts**",
        ]
        for i, it in enumerate(selected[:8], 1):
            hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:130]
            det_lines.append(f"- **[{i}]** {hl} — *{it.get('source', '')}* (`{it.get('category', '')}` · `{it.get('sentiment', 'Neutral')}`)")

        sys_p = (
            "You are the Digital & Social Media Analyst advising the First Secretary at the Indian Embassy in Kathmandu. "
            "Analyze the **Social Media Trends** below. Structure cleanly into:\n"
            "1) **Viral Narratives & Trending Discussions** (cite [1], [2], etc.)\n"
            "2) **Key Voices & Sentiment Drivers**\n"
            "3) **Amplification Risk & Monitoring Priority**"
        )
        usr_ctx = (
            f"Scope: {scope_label} | Window: {timeframe_label} | Social Posts: {len(work)} | Net Tone: {soc_idx:+d}\n"
            f"Tone Mix: Alert={tone_cnt.get('Alert / Critical', 0)}, Neg={tone_cnt.get('Negative', 0)}, Pos={tone_cnt.get('Positive', 0)}\n"
            f"Trending Tags: {tags_str}\n"
            f"Recurring Topics: {cluster_str}\n"
            f"Vocal Accounts: {voices_str}"
        )
        return sys_p, usr_ctx, selected, "\n".join(det_lines)

    if skill_id == "press_vs_x":
        p_cnt = Counter(str(r.get("sentiment") or "Neutral") for r in press_all)
        s_cnt = Counter(str(r.get("sentiment") or "Neutral") for r in social_all)
        p_idx = compute_net_sentiment_index(dict(p_cnt))
        s_idx = compute_net_sentiment_index(dict(s_cnt))
        div = s_idx - p_idx

        p_cats = Counter(str(r.get("category") or "Other") for r in press_all)
        s_cats = Counter(str(r.get("category") or "Other") for r in social_all)
        p_tot = max(1, len(press_all))
        s_tot = max(1, len(social_all))

        p_clusters = {t for t, _, _ in _extract_topic_clusters(press_all, min_outlets=2, top_n=12)}
        s_clusters = _extract_topic_clusters(social_all, min_outlets=2, top_n=10)
        x_only = [(t, sc, ci) for t, sc, ci in s_clusters if t not in p_clusters]

        # Interleave top divergent social alerts + top press items for comparison
        soc_alerts = [r for r in social_all if r.get("sentiment") in ("Alert / Critical", "Negative")] or social_all
        selected: List[Dict[str, Any]] = []
        for idx_i in range(6):
            if idx_i < len(soc_alerts):
                selected.append(soc_alerts[idx_i])
            if idx_i < len(press_all):
                selected.append(press_all[idx_i])
        selected = selected[:12]

        div_lbl = "Social significantly more critical than Press" if div <= -10 else ("Social more upbeat than Press" if div >= 10 else "Press and Social broadly aligned")
        x_only_str = ", ".join(f"`{t}` ({sc} X voices)" for t, sc, _ in x_only[:5]) or "None — X topics mirror press"

        det_lines = [
            f"### Press vs X Divergence · {scope_label}",
            f"*Window: {timeframe_label or 'Active'} · Press: {len(press_all):,} (`{p_idx:+d}`) vs Social: {len(social_all):,} (`{s_idx:+d}`) · **Δ {div:+d}** ({div_lbl})*",
            "\n**Attention Share Comparison (Press vs Social)**",
        ]
        for c_name in ("India in Nepal", "China in Nepal", "Nepal Internal", "Nepal External", "Economy"):
            pp = round((p_cats.get(c_name, 0) / p_tot) * 100, 1)
            sp = round((s_cats.get(c_name, 0) / s_tot) * 100, 1)
            det_lines.append(f"- **{c_name}:** Press `{pp}%` ({p_cats.get(c_name, 0)}) vs Social `{sp}%` ({s_cats.get(c_name, 0)})")
        det_lines.append(f"\n**X-Only Emerging Topics (Early Warning):** {x_only_str}")
        det_lines.append("\n**Key Divergent Evidence**")
        for i, it in enumerate(selected[:8], 1):
            hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:125]
            det_lines.append(f"- **[{i}]** {hl} — *{it.get('source', '')}* (`{it.get('stream', '')}` · `{it.get('sentiment', 'Neutral')}`)")

        sys_p = (
            "You are advising the First Secretary (Media & Social Media) at the Indian Embassy in Kathmandu on **Press vs X Narrative Divergence**. "
            "Structure cleanly into:\n"
            "1) **Tone & Attention Gap** (Mainstream Press vs X)\n"
            "2) **X-Only Viral Narratives / Early Warnings** (cite [1], [2], etc.)\n"
            "3) **Rebuttal / Clarification Assessment** (Monitor vs Proactive Press Clarification)"
        )
        usr_ctx = (
            f"Scope: {scope_label} | Window: {timeframe_label}\n"
            f"Press: {len(press_all)} items (Index {p_idx:+d}, Alert={p_cnt.get('Alert / Critical', 0)}, Neg={p_cnt.get('Negative', 0)})\n"
            f"Social: {len(social_all)} items (Index {s_idx:+d}, Alert={s_cnt.get('Alert / Critical', 0)}, Neg={s_cnt.get('Negative', 0)}) | Delta={div:+d}\n"
            f"X-Only Topics: {x_only_str}"
        )
        return sys_p, usr_ctx, selected, "\n".join(det_lines)

    if skill_id == "evening_digest":
        cat_cnt = Counter(str(r.get("category") or "Other") for r in items)
        stream_cnt = Counter(str(r.get("stream") or "Other") for r in items)
        hour_cnt = Counter(
            r["hour"].strftime("%I %p").lstrip("0")
            for r in items
            if hasattr(r.get("hour"), "strftime")
        )
        peak_hr = hour_cnt.most_common(1)[0] if hour_cnt else ("N/A", 0)
        p_idx = compute_net_sentiment_index(dict(Counter(str(r.get("sentiment") or "Neutral") for r in press_all)))
        s_idx = compute_net_sentiment_index(dict(Counter(str(r.get("sentiment") or "Neutral") for r in social_all)))
        unresolved = [r for r in items if r.get("sentiment") in ("Alert / Critical", "Negative")]

        # Balanced wrap-up across key pillars: India in Nepal, Indian Press, China, Internal, Economy
        selected: List[Dict[str, Any]] = []
        seen_lk = set()
        for bucket in (
            [r for r in items if r.get("category") == "India in Nepal"][:3],
            [r for r in items if r.get("stream") == "Indian Press"][:2],
            [r for r in items if r.get("category") == "China in Nepal"][:2],
            [r for r in items if r.get("category") == "Nepal Internal"][:2],
            [r for r in items if r.get("category") == "Economy"][:2],
            unresolved[:3],
        ):
            for it in bucket:
                lk = it.get("link") or it.get("title")
                if lk not in seen_lk:
                    seen_lk.add(lk)
                    selected.append(it)
                if len(selected) >= 12:
                    break
            if len(selected) >= 12:
                break

        det_lines = [
            f"### First Secretary Evening Digest · {scope_label}",
            f"*Window: {timeframe_label or 'Active'} · Day Total: {len(items):,} items (Nepali `{stream_cnt.get('Nepali Media', 0)}`, Indian `{stream_cnt.get('Indian Press', 0)}`, Social `{stream_cnt.get('Social Media', 0)}`) · Peak Hour `{peak_hr[0]}` ({peak_hr[1]} items)*",
            "\n**End-of-Day Pillar Wrap-Up**",
            f"- **India in Nepal:** `{cat_cnt.get('India in Nepal', 0)}` · **China in Nepal:** `{cat_cnt.get('China in Nepal', 0)}` · **Nepal Internal:** `{cat_cnt.get('Nepal Internal', 0)}` · **Nepal External:** `{cat_cnt.get('Nepal-External', 0)}` · **Economy:** `{cat_cnt.get('Economy', 0)}`",
            f"- **Closing Tone:** Press `{p_idx:+d}` vs Social `{s_idx:+d}` · Unresolved Alert/Negative `{len(unresolved)}` items",
            "\n**Key Developments of the Day**",
        ]
        for i, it in enumerate(selected[:8], 1):
            hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:130]
            det_lines.append(f"- **[{i}]** {hl} — *{it.get('source', '')}* (`{it.get('category', '')}` · `{it.get('sentiment', 'Neutral')}`)")
        det_lines.append("\n**Overnight Watch & Tomorrow's Follow-Up**")
        det_lines.append(f"- **Carry-Over Risks:** `{len(unresolved)}` unresolved critical/negative items require overnight tracking for tomorrow's morning SitRep.")
        det_lines.append("- **Cable / Export:** Use **Export** in the side rail to download the formatted end-of-day Word digest.")

        sys_p = (
            "You are drafting the **Evening Digest** for the First Secretary (Media & Social Media) at the Indian Embassy in Kathmandu "
            "as an end-of-day diplomatic wrap-up. Use ONLY the quantitative pulse and numbered items below, citing [1], [2], etc. Structure into:\n"
            "1) **Day's Main Takeaways Across Pillars** (India-Nepal, Internal, Economy, Regional)\n"
            "2) **Closing Press vs Social Tone**\n"
            "3) **Overnight Watch & Tomorrow's Follow-Up**"
        )
        usr_ctx = (
            f"Scope: {scope_label} | Window: {timeframe_label} | Total: {len(items)} (Peak {peak_hr[0]}: {peak_hr[1]})\n"
            f"Pillars: India={cat_cnt.get('India in Nepal', 0)}, China={cat_cnt.get('China in Nepal', 0)}, Internal={cat_cnt.get('Nepal Internal', 0)}, External={cat_cnt.get('Nepal-External', 0)}, Economy={cat_cnt.get('Economy', 0)}\n"
            f"Closing Tone: Press={p_idx:+d}, Social={s_idx:+d} | Unresolved Alert/Neg={len(unresolved)}"
        )
        return sys_p, usr_ctx, selected, "\n".join(det_lines)

    # Default / "morning_sitrep"
    cat_cnt = Counter(str(r.get("category") or "Other") for r in items)
    stream_cnt = Counter(str(r.get("stream") or "Other") for r in items)
    theme_cnt: Counter = Counter()
    for r in items:
        for th in (r.get("themes") or detect_geopolitical_themes(f"{r.get('headline_en', '')} {r.get('summary', '')}")):
            if th != "General Diplomacy & Policy":
                theme_cnt[th] += 1

    p_idx = compute_net_sentiment_index(dict(Counter(str(r.get("sentiment") or "Neutral") for r in press_all)))
    s_idx = compute_net_sentiment_index(dict(Counter(str(r.get("sentiment") or "Neutral") for r in social_all)))
    alerts = [r for r in items if r.get("sentiment") == "Alert / Critical"]
    negs = [r for r in items if r.get("sentiment") == "Negative"]
    india_items = [r for r in items if r.get("category") == "India in Nepal"]
    pos_items = [r for r in items if r.get("sentiment") == "Positive"]

    selected = []
    seen_lk = set()
    for bucket in (india_items[:4], alerts[:4], negs[:2], pos_items[:2], items[:6]):
        for it in bucket:
            lk = it.get("link") or it.get("title")
            if lk not in seen_lk:
                seen_lk.add(lk)
                selected.append(it)
            if len(selected) >= 12:
                break
        if len(selected) >= 12:
            break

    th_str = ", ".join(f"{k} ({v})" for k, v in theme_cnt.most_common(4)) or "General Diplomacy"
    det_lines = [
        f"### First Secretary Morning Digest · {scope_label}",
        f"*Window: {timeframe_label or 'Active'} · Pool: {len(items):,} items (Nepali `{stream_cnt.get('Nepali Media', 0)}`, Indian `{stream_cnt.get('Indian Press', 0)}`, Social `{stream_cnt.get('Social Media', 0)}`)*",
        "\n**Diplomatic Pulse**",
        f"- **Geopolitical Share:** India in Nepal `{cat_cnt.get('India in Nepal', 0)}` · China in Nepal `{cat_cnt.get('China in Nepal', 0)}` · Nepal External `{cat_cnt.get('Nepal-External', 0)}` · Nepal Internal `{cat_cnt.get('Nepal Internal', 0)}` · Economy `{cat_cnt.get('Economy', 0)}`",
        f"- **Tone & Alerts:** Press Index `{p_idx:+d}` vs Social Index `{s_idx:+d}` (Δ `{s_idx - p_idx:+d}`) · `{len(alerts)}` Alert / `{len(negs)}` Negative signals",
        f"- **Strategic Themes:** {th_str}",
        "\n**Priority Briefing Items**",
    ]
    for i, it in enumerate(selected[:8], 1):
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:130]
        det_lines.append(f"- **[{i}]** {hl} — *{it.get('source', '')}* (`{it.get('category', '')}` · `{it.get('sentiment', 'Neutral')}`)")
    det_lines.append("\n**Embassy Action Checklist**")
    det_lines.append(f"- **Rebuttal / Watch:** `{len(alerts) + len(negs)}` critical/negative items in scope — verify top flagged India-related stories before morning huddle.")
    det_lines.append("- **Next Step:** Click **News Trends**, **Social Media Trends**, or **Press vs X Divergence** in the sidebar to drill deeper.")

    sys_p = (
        "You are drafting the **Morning Digest** for the First Secretary (Media & Social Media) at the Indian Embassy in Kathmandu "
        "to brief the Ambassador / DCM. Use ONLY the quantitative pulse and numbered items below, citing [1], [2], etc. Structure into:\n"
        "1) **Executive Flash (3 bullets)**\n"
        "2) **India-Nepal & Geopolitical Signals**\n"
        "3) **Alert Watch & Recommended Talking Points**"
    )
    usr_ctx = (
        f"Scope: {scope_label} | Window: {timeframe_label} | Total: {len(items)} (Nepali={stream_cnt.get('Nepali Media', 0)}, Indian={stream_cnt.get('Indian Press', 0)}, Social={stream_cnt.get('Social Media', 0)})\n"
        f"Categories: India={cat_cnt.get('India in Nepal', 0)}, China={cat_cnt.get('China in Nepal', 0)}, Internal={cat_cnt.get('Nepal Internal', 0)}, External={cat_cnt.get('Nepal-External', 0)}, Economy={cat_cnt.get('Economy', 0)}\n"
        f"Tone: Press={p_idx:+d}, Social={s_idx:+d}, Alerts={len(alerts)}, Negative={len(negs)} | Themes: {th_str}"
    )
    return sys_p, usr_ctx, selected, "\n".join(det_lines)


def stream_diplomatic_skill(
    skill_id: str,
    pool_items: List[Dict[str, Any]],
    snap: Optional[Dict[str, Any]] = None,
    scope_label: str = "All Streams",
    timeframe_label: str = "",
    user: Optional[Dict[str, Any]] = None,
    out_meta: Optional[Dict[str, Any]] = None,
    out_items: Optional[List[Dict[str, Any]]] = None,
) -> Generator[str, None, None]:
    """
    Executes one of the 4 dedicated First Secretary skill workflows (`morning_sitrep`,
    `news_trends`, `social_trends`, `press_vs_x`) using specialized clustering & metrics,
    streaming via AI when online or outputting the full quantitative brief when offline.
    """
    sys_p, usr_ctx, selected, det_md = _build_skill_bundle(
        skill_id, pool_items, snap=snap, scope_label=scope_label, timeframe_label=timeframe_label
    )
    if isinstance(out_items, list):
        out_items.clear()
        out_items.extend(selected)

    def _emit_det() -> Generator[str, None, None]:
        if isinstance(out_meta, dict):
            out_meta["ok"] = True
            out_meta["engine_label"] = "Deterministic Engine"
            out_meta["tier_number"] = 0
            out_meta["tier_badge"] = "Deterministic Intelligence Engine (No-AI Mode)"
        yield det_md

    access = check_user_ai_access(user, feature="qa")
    if not access["allowed"] or not selected:
        yield from _emit_det()
        return

    ctx_lines = []
    for idx, it in enumerate(selected[:8], 1):
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:140]
        snip = re.sub(r"\s+", " ", str(it.get("summary") or it.get("content") or "")).strip()[:160]
        ctx_lines.append(
            f"[{idx}] ({it.get('stream', '')} · {it.get('source', '')} · {it.get('category', '')} · {it.get('sentiment', 'Neutral')} · {it.get('timestamp', '')}) {hl} — {snip}"
        )

    messages = [
        {"role": "system", "content": sys_p},
        {"role": "user", "content": f"{usr_ctx}\n\nMonitored Evidence:\n" + "\n".join(ctx_lines)},
    ]

    def _set_qa_meta(eng_lbl: str, ok: bool = True) -> None:
        if isinstance(out_meta, dict):
            out_meta["ok"] = ok
            out_meta["engine_label"] = eng_lbl
            out_meta["tier_number"] = detect_engine_tier(eng_lbl)
            out_meta["tier_badge"] = format_honest_tier_badge(eng_lbl)

    if is_ai_circuit_open():
        if _is_cf_ai_configured():
            cf_status: Dict[str, Any] = {}
            yield from _stream_cf_qa_answer(
                messages,
                max_tokens=600,
                temperature=0.2,
                user=user,
                set_meta=_set_qa_meta,
                status=cf_status,
                badge_reason="while Local GPU is offline",
            )
            if cf_status.get("ok"):
                return
        _log_ai_usage(user, feature="qa", fallback_used=True)
        yield from _emit_det()
        return

    acquired = _GPU_SEMAPHORE.acquire(timeout=LOCAL_AI_QUEUE_TIMEOUT_SECS)
    if not acquired:
        if _is_cf_ai_configured():
            cf_status: Dict[str, Any] = {}
            yield from _stream_cf_qa_answer(
                messages,
                max_tokens=600,
                temperature=0.2,
                user=user,
                set_meta=_set_qa_meta,
                status=cf_status,
                badge_reason="while Local GPU is busy",
            )
            if cf_status.get("ok"):
                return
        yield from _emit_det()
        return

    t0 = time.perf_counter()
    approx_out_chars = 0
    remote = is_local_ai_remote()
    stream_timeout = httpx.Timeout(60.0, connect=(4.0 if remote else 10.0))
    try:
        payload = {
            "model": "local-gpu-model",
            "messages": messages,
            "max_tokens": 520,
            "temperature": 0.2,
            "chat_template_kwargs": {"enable_thinking": False},
            "stream": True,
        }
        with _http_client_session(stream_timeout) as client:
            with client.stream(
                "POST",
                f"{_get_local_ai_base_url()}/chat/completions",
                json=payload,
                headers=_ai_request_headers(),
                timeout=stream_timeout,
            ) as resp:
                resp.raise_for_status()
                for raw_line in resp.iter_lines():
                    if not raw_line:
                        continue
                    line_str = raw_line.decode("utf-8", errors="ignore") if isinstance(raw_line, bytes) else raw_line
                    if not line_str.startswith("data:"):
                        continue
                    data_str = line_str[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                        delta = (chunk.get("choices") or [{}])[0].get("delta", {}).get("content")
                        if delta:
                            approx_out_chars += len(delta)
                            yield delta
                    except Exception:
                        continue
        _record_ai_success()
        _set_qa_meta(LOCAL_AI_MODEL_LABEL, ok=True)
        _log_ai_usage(
            user,
            feature="qa",
            prompt_tokens=sum(len(m["content"]) for m in messages) // 4,
            completion_tokens=max(1, approx_out_chars // 4),
            latency_ms=int((time.perf_counter() - t0) * 1000),
            model_name=LOCAL_AI_MODEL_LABEL,
        )
    except Exception as exc:
        _record_ai_failure(type(exc).__name__)
        if _is_cf_ai_configured():
            cf_status: Dict[str, Any] = {}
            yield from _stream_cf_qa_answer(
                messages,
                max_tokens=600,
                temperature=0.2,
                user=user,
                set_meta=_set_qa_meta,
                status=cf_status,
                badge_reason="while Local GPU is offline",
            )
            if cf_status.get("ok"):
                return
        _log_ai_usage(user, feature="qa", fallback_used=True)
        yield from _emit_det()
    finally:
        _GPU_SEMAPHORE.release()


def stream_ask_the_monitor(
    question: str,
    context_items: List[Dict[str, Any]],
    timeframe_label: str = "",
    user: Optional[Dict[str, Any]] = None,
    out_meta: Optional[Dict[str, Any]] = None,
    snap: Optional[Dict[str, Any]] = None,
    snap_summary: str = "",
    chat_history: Optional[List[Dict[str, Any]]] = None,
) -> Generator[str, None, None]:
    """
    Streams an executive diplomatic answer grounded strictly in `context_items` for `st.write_stream`.
    Cites numbered items `[1]`, `[2]`, etc. Automatically falls back to deterministic intelligence
    when AI is offline, restricted, or quota-limited.
    """
    access = check_user_ai_access(user, feature="qa")
    if _is_casual_greeting(question):
        total_n = int((snap or {}).get("total_count") or len(context_items))
        if isinstance(out_meta, dict):
            out_meta["ok"] = True
            out_meta["tier_badge"] = ""
        yield (
            f"Namaste. Ready to assist with **{total_n:,} monitored items**"
            + (f" ({timeframe_label}). " if timeframe_label else ". ")
            + "You can ask for a **Morning Digest**, **Evening Digest**, **News Trends**, **Social Media Trends**, **Press vs X Divergence**, or **talking points** on any breaking story."
        )
        return

    if not access["allowed"]:
        yield from stream_deterministic_embassy_brief(
            question, context_items, snap=snap, timeframe_label=timeframe_label, out_meta=out_meta
        )
        return

    if not context_items:
        yield from stream_deterministic_embassy_brief(
            question, context_items, snap=snap, timeframe_label=timeframe_label, out_meta=out_meta
        )
        return

    ctx_lines: List[str] = []
    for idx, it in enumerate(context_items[:8], 1):
        stream_lbl = str(it.get("stream") or "News")
        src = str(it.get("source") or "")
        cat = str(it.get("category") or "")
        tone = str(it.get("sentiment") or "Neutral")
        ts = str(it.get("timestamp") or "")
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:140]
        snip = re.sub(r"\s+", " ", str(it.get("summary") or it.get("content") or "")).strip()[:170]
        ctx_lines.append(f"[{idx}] ({stream_lbl} · {src} · {cat} · {tone} · {ts}) {hl} — {snip}")

    hist_lines: List[str] = []
    for hm in (chat_history or [])[-4:]:
        h_role = "First Secretary" if hm.get("role") == "user" else "Assistant"
        h_txt = re.sub(r"\s+", " ", str(hm.get("content") or "")).strip()[:240]
        if h_txt:
            hist_lines.append(f"{h_role}: {h_txt}")

    messages = [
        {
            "role": "system",
            "content": (
                "You are advising the First Secretary (Media, Information & Social Media) at the Embassy of India in Kathmandu. "
                "Answer concisely using ONLY the quantitative snapshot and numbered monitored items below. "
                "Cite sources inline as [1], [2], etc. Structure your response clearly with: "
                "1) **Key Takeaways** (grouped bullets), "
                "2) **Press vs Social / Geopolitical Signal** (note tone, India vs China/external balance, or divergence), and "
                "3) **Embassy Action / Talking Points** (practical diplomatic points or whether rebuttal/monitoring is needed). "
                "Never invent facts outside the provided items."
            ),
        },
        {
            "role": "user",
            "content": (
                (f"Active Window: {timeframe_label}\n" if timeframe_label else "")
                + (f"Quantitative Snapshot: {snap_summary}\n" if snap_summary else "")
                + (f"Recent Conversation:\n" + "\n".join(hist_lines) + "\n\n" if hist_lines else "")
                + "Monitored Evidence:\n"
                + "\n".join(ctx_lines)
                + f"\n\nFirst Secretary Query: {question.strip()}"
            ),
        },
    ]

    def _set_qa_meta(eng_lbl: str, ok: bool = True) -> None:
        if isinstance(out_meta, dict):
            out_meta["ok"] = ok
            out_meta["engine_label"] = eng_lbl
            out_meta["tier_number"] = detect_engine_tier(eng_lbl)
            out_meta["tier_badge"] = format_honest_tier_badge(eng_lbl)

    if is_ai_circuit_open():
        if _is_cf_ai_configured():
            cf_status: Dict[str, Any] = {}
            yield from _stream_cf_qa_answer(
                messages,
                max_tokens=560,
                temperature=0.2,
                user=user,
                set_meta=_set_qa_meta,
                status=cf_status,
                badge_reason="while Local GPU is offline",
            )
            if cf_status.get("ok"):
                return
        _log_ai_usage(user, feature="qa", fallback_used=True)
        yield from stream_deterministic_embassy_brief(
            question, context_items, snap=snap, timeframe_label=timeframe_label, out_meta=out_meta
        )
        return

    acquired = _GPU_SEMAPHORE.acquire(timeout=LOCAL_AI_QUEUE_TIMEOUT_SECS)
    if not acquired:
        if _is_cf_ai_configured():
            cf_status: Dict[str, Any] = {}
            yield from _stream_cf_qa_answer(
                messages,
                max_tokens=560,
                temperature=0.2,
                user=user,
                set_meta=_set_qa_meta,
                status=cf_status,
                badge_reason="while Local GPU is busy",
            )
            if cf_status.get("ok"):
                return
        yield from stream_deterministic_embassy_brief(
            question, context_items, snap=snap, timeframe_label=timeframe_label, out_meta=out_meta
        )
        return

    t0 = time.perf_counter()
    approx_out_chars = 0
    remote = is_local_ai_remote()
    stream_timeout = httpx.Timeout(60.0, connect=(4.0 if remote else 10.0))
    try:
        payload = {
            "model": "local-gpu-model",
            "messages": messages,
            "max_tokens": 380,
            "temperature": 0.2,
            "chat_template_kwargs": {"enable_thinking": False},
            "stream": True,
        }
        with _http_client_session(stream_timeout) as client:
            with client.stream(
                "POST",
                f"{_get_local_ai_base_url()}/chat/completions",
                json=payload,
                headers=_ai_request_headers(),
                timeout=stream_timeout,
            ) as resp:
                resp.raise_for_status()
                in_think_block = False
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
                        if not delta:
                            continue
                        low_d = delta.lower()
                        if "<think>" in low_d or "<|think|>" in low_d:
                            in_think_block = True
                        if in_think_block:
                            if "</think>" in low_d or "<|/think|>" in low_d:
                                in_think_block = False
                                delta = re.sub(r"^.*?</(?:think|\|think\|)>", "", delta, flags=re.IGNORECASE | re.DOTALL)
                            else:
                                continue
                        if delta:
                            approx_out_chars += len(delta)
                            yield delta
                    except Exception:
                        continue
        _record_ai_success()
        _set_qa_meta(LOCAL_AI_MODEL_LABEL, ok=True)
        _log_ai_usage(
            user,
            feature="qa",
            prompt_tokens=sum(len(m["content"]) for m in messages) // 4,
            completion_tokens=max(1, approx_out_chars // 4),
            latency_ms=int((time.perf_counter() - t0) * 1000),
            model_name=LOCAL_AI_MODEL_LABEL,
        )
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response is not None else 0
        if code in (401, 403):
            _set_qa_meta("", ok=False)
            _log_ai_usage(user, feature="qa", fallback_used=True)
            yield (
                "\n\n*(Authentication error `401 Unauthorized` from Local GPU tunnel. "
                "Verify `LOCAL_AI_API_KEY` in Streamlit Cloud Secrets matches your host `.env`, or restart `run_local_tunnel.sh` to auto-sync it.)*"
            )
        else:
            _record_ai_failure(f"HTTP_{code}", immediate=(remote and code in _REMOTE_DEAD_ORIGIN_STATUSES))
            if _is_cf_ai_configured():
                cf_status: Dict[str, Any] = {}
                yield from _stream_cf_qa_answer(
                    messages,
                    max_tokens=520,
                    temperature=0.2,
                    user=user,
                    set_meta=_set_qa_meta,
                    status=cf_status,
                    badge_reason="while Local GPU is offline",
                )
                if cf_status.get("ok"):
                    return
            _log_ai_usage(user, feature="qa", fallback_used=True)
            yield from stream_deterministic_embassy_brief(
                question, context_items, snap=snap, timeframe_label=timeframe_label, out_meta=out_meta
            )
    except Exception as exc:
        _record_ai_failure(type(exc).__name__)
        if _is_cf_ai_configured():
            cf_status: Dict[str, Any] = {}
            yield from _stream_cf_qa_answer(
                messages,
                max_tokens=560,
                temperature=0.2,
                user=user,
                set_meta=_set_qa_meta,
                status=cf_status,
                badge_reason="while Local GPU is offline",
            )
            if cf_status.get("ok"):
                return
        _log_ai_usage(user, feature="qa", fallback_used=True)
        yield from stream_deterministic_embassy_brief(
            question, context_items, snap=snap, timeframe_label=timeframe_label, out_meta=out_meta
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

    eng_lbl = _resolve_engine_label(res)
    _log_ai_usage(
        user,
        feature="digest",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        model_name=eng_lbl,
    )
    return {"ok": True, "headlines": out_list, "engine_label": eng_lbl}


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
        _log_ai_usage(user, feature="triage", cached_hit=True, model_name=str(cached.get("engine_label") or LOCAL_AI_MODEL_LABEL))
        return {
            "ok": True,
            "cached": True,
            "verdict": str(cached["verdict"]),
            "reason": str(cached.get("reason") or "").strip(),
            "engine_label": _format_cached_engine_label(cached.get("engine_label")),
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

    eng_lbl = _resolve_engine_label(res)
    payload = {"verdict": verdict, "reason": why or f"AI verdict: {verdict}", "engine_label": eng_lbl}
    _save_cached_response(ckey, feature="triage", item_id=item_id or link or clean_title[:50], payload=payload)
    _log_ai_usage(
        user,
        feature="triage",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        model_name=eng_lbl,
    )
    return {
        "ok": True,
        "cached": False,
        "verdict": verdict,
        "reason": payload["reason"],
        "engine_label": eng_lbl,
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
        _log_ai_usage(user, feature="classify", cached_hit=True, model_name=str(cached.get("engine_label") or LOCAL_AI_MODEL_LABEL))
        return {
            "ok": True,
            "cached": True,
            "category": str(cached["category"]),
            "reason": str(cached.get("reason") or "").strip(),
            "engine_label": _format_cached_engine_label(cached.get("engine_label")),
        }

    cats_desc = (
        "1. India in Nepal (STRICT: India-Nepal ties, Indian embassy/projects/border/bilateral deals; third-country Indian domestic news with NO Nepal link goes to International News)\n"
        "2. China in Nepal (STRICT: China-Nepal ties, BRI, Chinese embassy/projects/border; pure Chinese domestic news with NO Nepal link goes to International News)\n"
        "3. Bangladesh in Nepal (STRICT: Bangladesh-Nepal ties, 40MW power trade, transit; pure Bangladesh news with NO Nepal link goes to International News)\n"
        "4. Pakistan in Nepal (STRICT: Pakistan-Nepal diplomatic, SAARC, trade; pure Pakistan news with NO Nepal link goes to International News)\n"
        "5. Nepal Internal (Nepal domestic politics, govt, parliament, judiciary, security, disasters, society, education, health, culture, sports)\n"
        "6. Nepal-External (Nepal relations with US, EU, UN, Japan, Gulf, multilateral bodies)\n"
        "7. Economy (STRICT: ONLY Nepal economy — NEPSE, NRB, Nepal banking/budget/inflation/trade; foreign/global market news without Nepal goes to International News)\n"
        "8. International News (global or foreign domestic news with no substantive Nepal link)\n"
        "9. Uncategorized (only if truly impossible to classify)"
    )
    json_instr = (
        'Return ONLY valid JSON: {"category": "<exact category name>"}'
        if not interactive
        else 'Return ONLY valid JSON: {"category": "<exact category name>", "reason": "short reason"}'
    )
    messages = [
        {
            "role": "system",
            "content": (
                "Classify this news item into EXACTLY ONE of the 9 categories below. "
                + json_instr + "\n"
                + cats_desc
            ),
        },
        {
            "role": "user",
            "content": f"Source: {source or 'Portal'}\nHeadline: {clean_title}\nExcerpt: {snip}",
        },
    ]
    res = _call_local_chat_completion(messages, max_tokens=(36 if not interactive else 80), temperature=0.05, interactive=interactive)
    if not res.get("ok"):
        _log_ai_usage(user, feature="classify", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    parsed = _parse_json_object(res["text"])
    raw_cat = str((parsed or {}).get("category") or "").strip()
    canon_cat = canonical_category(raw_cat)
    if canon_cat not in STRUCTURED_CATEGORIES:
        _log_ai_usage(user, feature="classify", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": "invalid_category"}

    eng_lbl = _resolve_engine_label(res)
    why = re.sub(r"\s+", " ", str((parsed or {}).get("reason") or "")).strip()[:180]
    payload = {"category": canon_cat, "reason": why or f"Classified by {eng_lbl}", "engine_label": eng_lbl}
    _save_cached_response(ckey, feature="classify", item_id=item_id or clean_title[:50], payload=payload)
    _log_ai_usage(
        user,
        feature="classify",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        model_name=eng_lbl,
    )
    return {
        "ok": True,
        "cached": False,
        "category": canon_cat,
        "reason": payload["reason"],
        "engine_label": eng_lbl,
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

    ckey = _make_cache_key("social_senti_v2", item_id or author_name[:40], clean_txt[:600])
    cached = _get_cached_response(ckey)
    if cached and cached.get("sentiment") in ("Alert / Critical", "Negative", "Neutral", "Positive"):
        _log_ai_usage(user, feature="sentiment", cached_hit=True, model_name=str(cached.get("engine_label") or LOCAL_AI_MODEL_LABEL))
        return {
            "ok": True,
            "cached": True,
            "sentiment": str(cached["sentiment"]),
            "is_sarcasm_or_rhetoric": bool(cached.get("is_sarcasm_or_rhetoric")),
            "reason": str(cached.get("reason") or "").strip(),
            "engine_label": _format_cached_engine_label(cached.get("engine_label")),
        }

    messages = [
        {
            "role": "system",
            "content": (
                "Analyze this Nepali/English social media post. Keyword rules flagged it as "
                f"'{current_sentiment}'. Determine if it is:\n"
                "- \"Alert / Critical\": genuine disaster, violence, arrest, major diplomatic crisis, or urgent policy failure\n"
                "- \"Negative\": harsh political criticism, partisan attack, economic/policy complaint, or negative commentary that is NOT an urgent security/disaster/arrest alert\n"
                "- \"Neutral\": routine factual/informational post, mild commentary, or sarcastic remark without strong negative sentiment\n"
                "- \"Positive\": constructive achievement, agreement, praise, or good news\n"
                "Return ONLY JSON: {\"sentiment\": \"Alert / Critical\"|\"Negative\"|\"Neutral\"|\"Positive\", "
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
    if senti not in ("Alert / Critical", "Negative", "Neutral", "Positive"):
        low = senti.lower()
        if "alert" in low or "critical" in low:
            senti = "Alert / Critical"
        elif "neg" in low or "friction" in low:
            senti = "Negative"
        elif "pos" in low:
            senti = "Positive"
        elif "neu" in low:
            senti = "Neutral"
        else:
            _log_ai_usage(user, feature="sentiment", fallback_used=True)
            return {"ok": False, "fallback": True, "reason": "parse_failed"}

    eng_lbl = _resolve_engine_label(res)
    is_rhet = bool((parsed or {}).get("is_sarcasm_or_rhetoric", False))
    why = re.sub(r"\s+", " ", str((parsed or {}).get("reason") or "")).strip()[:200]
    payload = {"sentiment": senti, "is_sarcasm_or_rhetoric": is_rhet, "reason": why or f"Verified as {senti}", "engine_label": eng_lbl}
    _save_cached_response(ckey, feature="sentiment", item_id=item_id or author_name[:40], payload=payload)
    _log_ai_usage(
        user,
        feature="sentiment",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        model_name=eng_lbl,
    )
    return {
        "ok": True,
        "cached": False,
        "sentiment": senti,
        "is_sarcasm_or_rhetoric": is_rhet,
        "reason": payload["reason"],
        "engine_label": eng_lbl,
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
        _log_ai_usage(user, feature="vetting", cached_hit=True, model_name=str(cached.get("engine_label") or LOCAL_AI_MODEL_LABEL))
        return {
            "ok": True,
            "cached": True,
            "category": str(cached["category"]),
            "role": str(cached.get("role") or ""),
            "profile_brief": str(cached.get("profile_brief") or ""),
            "nepal_relevant": bool(cached.get("nepal_relevant", True)),
            "risk_note": str(cached.get("risk_note") or ""),
            "engine_label": _format_cached_engine_label(cached.get("engine_label")),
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

    eng_lbl = _resolve_engine_label(res)
    payload = {
        "category": matched_cat,
        "role": role_str,
        "profile_brief": brief_str,
        "nepal_relevant": nepal_rel,
        "risk_note": risk_note,
        "engine_label": eng_lbl,
    }
    _save_cached_response(ckey, feature="vetting", item_id=f"{platform}:{clean_h}", payload=payload)
    _log_ai_usage(
        user,
        feature="vetting",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        model_name=eng_lbl,
    )
    return {"ok": True, "cached": False, **payload}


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

    def _clean_story_link(it: Dict[str, Any], hl: str) -> str:
        lnk = str(it.get("link") or "").strip()
        if lnk and "news.google.com" in lnk.lower():
            try:
                from nepal_fetcher import resolve_google_news_url
                res_u = resolve_google_news_url(lnk, title=hl)
                lnk = res_u if (res_u and "news.google.com" not in res_u.lower()) else ""
            except Exception:
                lnk = ""
        return lnk

    def _deterministic_fallback() -> str:
        lines = [f"*🇳🇵 NEPAL {period_label.upper()} BRIEFING*", ""]
        for idx, it in enumerate(picked, 1):
            hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()
            src = str(it.get("source") or "").strip()
            cat = str(it.get("app_category") or it.get("category") or "").strip()
            lnk = _clean_story_link(it, hl)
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
            "engine_label": "Tier 3 · Standard Template (AI Disabled for Account)",
        }

    story_lines = []
    for idx, it in enumerate(picked, 1):
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:150]
        src = str(it.get("source") or "").strip()
        cat = str(it.get("app_category") or it.get("category") or "").strip()
        snip = re.sub(r"\s+", " ", str(it.get("content") or it.get("summary") or "")).strip()[:180]
        lnk = _clean_story_link(it, hl)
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
            "engine_label": "Tier 3 · Standard Template (AI Offline Fallback)",
        }

    draft_txt = res["text"].strip()
    if not draft_txt or _has_devanagari(draft_txt):
        _log_ai_usage(user, feature="whatsapp_roundup", fallback_used=True)
        return {
            "ok": True,
            "ai_powered": False,
            "draft_text": _deterministic_fallback(),
            "story_count": len(picked),
            "engine_label": "Tier 3 · Standard Template (Validation Fallback)",
        }

    eng_lbl = _resolve_engine_label(res)
    _log_ai_usage(
        user,
        feature="whatsapp_roundup",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        model_name=eng_lbl,
    )
    return {
        "ok": True,
        "ai_powered": True,
        "draft_text": draft_txt,
        "story_count": len(picked),
        "engine_label": eng_lbl,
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
        _log_ai_usage(user, feature="brief", cached_hit=True, model_name=str(cached.get("engine_label") or LOCAL_AI_MODEL_LABEL))
        return {
            "ok": True,
            "cached": True,
            "translated_title": _normalize_ai_english_text(str(cached.get("translated_title") or "").strip()),
            "translated_text": _normalize_ai_english_text(str(cached.get("translated_text") or "").strip(), preserve_lines=True),
            "engine_label": _format_cached_engine_label(cached.get("engine_label")),
        }

    # Group paragraphs into ~1,200-char chunks so prompt + output fit comfortably inside 4096 context
    chunks: List[List[str]] = []
    cur_buf: List[str] = []
    cur_len = 0
    for p in clean_paras:
        if cur_buf and (cur_len + len(p) + 2 > 1200):
            chunks.append(cur_buf)
            cur_buf = [p]
            cur_len = len(p)
        else:
            cur_buf.append(p)
            cur_len += len(p) + (2 if cur_buf else 0)
    if cur_buf:
        chunks.append(cur_buf)

    total_steps = (1 if (clean_title and _has_devanagari(clean_title)) else 0) + len(chunks)
    done_steps = 0
    tot_in_tok = 0
    tot_out_tok = 0
    tot_ms = 0
    ai_engines_used: List[str] = []
    used_mt_chunk_fallback = False

    def _prog(msg: str, frac_override: Optional[float] = None) -> None:
        if on_progress and total_steps > 0:
            try:
                val = frac_override if frac_override is not None else (0.12 + 0.84 * (done_steps / total_steps))
                on_progress(msg, min(0.96, max(0.01, val)))
            except Exception:
                pass

    def _mt_fallback_title(raw_hl: str) -> str:
        try:
            from nepal_summarizer import _translate_ne_to_en_with_meta, _translation_succeeded
            tr_hl, _ = _translate_ne_to_en_with_meta(raw_hl, timeout=10, source_lang=source_lang, force_translate=True)
            if tr_hl and _translation_succeeded(raw_hl, tr_hl) and not _has_devanagari(tr_hl):
                return _normalize_ai_english_text(tr_hl)
        except Exception:
            pass
        return ""

    def _mt_fallback_chunk(chunk_paras: List[str]) -> str:
        try:
            from nepal_summarizer import _translate_batch_to_en_with_meta, _translation_succeeded
            tr_paras, _ = _translate_batch_to_en_with_meta(chunk_paras, source_lang=source_lang, timeout=10)
            joined_fb = _normalize_ai_english_text("\n\n".join(tr_paras), preserve_lines=True)
            joined_orig = "\n\n".join(chunk_paras)
            if joined_fb and _translation_succeeded(joined_orig, joined_fb) and not _has_devanagari(joined_fb):
                return joined_fb
        except Exception:
            pass
        return ""

    translated_title = _normalize_ai_english_text(clean_title)
    translated_chunks: List[str] = []

    # Fast path for single-chunk articles: fold headline + body into ONE GPU call instead of 2 serial round-trips
    if clean_title and _has_devanagari(clean_title) and len(chunks) == 1 and _has_devanagari("\n\n".join(chunks[0])):
        _prog("AI translating headline & article…")
        body_txt = "\n\n".join(chunks[0])
        prepped_hl = _pre_normalize_devanagari(clean_title, source_lang=source_lang)
        prepped_bd = _pre_normalize_devanagari(body_txt, source_lang=source_lang)
        combo_res = _call_local_chat_completion(
            [
                {
                    "role": "system",
                    "content": (
                        f"Translate this {('Hindi' if source_lang == 'hi' else 'Nepali')} news headline and article "
                        "paragraphs into clear, accurate journalistic English. Preserve paragraph breaks, dates, "
                        "numbers, and proper nouns. Return ONLY valid JSON: "
                        '{"headline": "...", "body": "..."}'
                    ),
                },
                {"role": "user", "content": f"Headline: {prepped_hl}\n\nArticle:\n{prepped_bd}"},
            ],
            max_tokens=640,
            temperature=0.1,
        )
        parsed_c = _parse_json_object(combo_res.get("text") or "")
        hl_c = _normalize_ai_english_text(str((parsed_c or {}).get("headline") or "").strip())
        bd_c = _normalize_ai_english_text(str((parsed_c or {}).get("body") or "").strip(), preserve_lines=True)
        if combo_res.get("ok") and hl_c and bd_c and not _has_devanagari(hl_c) and not _has_devanagari(bd_c):
            eng_c = _resolve_engine_label(combo_res)
            payload = {"translated_title": hl_c, "translated_text": bd_c, "engine_label": eng_c}
            _save_cached_response(ckey, feature="brief", item_id=item_id or clean_title[:50], payload=payload)
            _log_ai_usage(
                user,
                feature="brief",
                prompt_tokens=combo_res.get("prompt_tokens", 0),
                completion_tokens=combo_res.get("completion_tokens", 0),
                latency_ms=combo_res.get("latency_ms", 0),
                model_name=eng_c,
            )
            return {
                "ok": True,
                "cached": False,
                "translated_title": hl_c,
                "translated_text": bd_c,
                "engine_label": eng_c,
            }

    if clean_title and _has_devanagari(clean_title):
        _prog("AI translating headline…")
        prepped_title = _pre_normalize_devanagari(clean_title, source_lang=source_lang)
        hl_res = _call_local_chat_completion(
            [
                {
                    "role": "system",
                    "content": (
                        f"Translate this {('Hindi' if source_lang == 'hi' else 'Nepali')} news headline into concise, "
                        "accurate journalistic English. Preserve proper nouns and numbers. Output ONLY the English headline."
                    ),
                },
                {"role": "user", "content": prepped_title},
            ],
            max_tokens=90,
            temperature=0.1,
        )
        hl_text = _normalize_ai_english_text((hl_res.get("text") or "").strip().strip("\""))
        if hl_res.get("ok") and hl_text and not _has_devanagari(hl_text):
            translated_title = hl_text
            ai_engines_used.append(_resolve_engine_label(hl_res))
            tot_in_tok += hl_res.get("prompt_tokens", 0)
            tot_out_tok += hl_res.get("completion_tokens", 0)
            tot_ms += hl_res.get("latency_ms", 0)
        else:
            mt_hl = _mt_fallback_title(clean_title)
            if not mt_hl:
                _log_ai_usage(user, feature="brief", fallback_used=True)
                return {"ok": False, "fallback": True, "reason": str(hl_res.get("error") or "headline_failed")}
            translated_title = mt_hl
            used_mt_chunk_fallback = True
        done_steps += 1

    for idx_c, ch_paras in enumerate(chunks, 1):
        ch_txt = "\n\n".join(ch_paras)
        _prog(f"AI translating section {idx_c}/{len(chunks)}…")
        if not _has_devanagari(ch_txt):
            translated_chunks.append(_normalize_ai_english_text(ch_txt, preserve_lines=True))
            done_steps += 1
            continue
        prepped_chunk = _pre_normalize_devanagari(ch_txt, source_lang=source_lang)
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
                {"role": "user", "content": prepped_chunk},
            ],
            max_tokens=560,
            temperature=0.1,
        )
        ch_out = _normalize_ai_english_text((ch_res.get("text") or "").strip(), preserve_lines=True)
        if ch_res.get("ok") and ch_out and not _has_devanagari(ch_out):
            translated_chunks.append(ch_out)
            ai_engines_used.append(_resolve_engine_label(ch_res))
            tot_in_tok += ch_res.get("prompt_tokens", 0)
            tot_out_tok += ch_res.get("completion_tokens", 0)
            tot_ms += ch_res.get("latency_ms", 0)
        else:
            # Per-chunk MT fallback so successful earlier GPU chunks are never thrown away
            mt_chunk = _mt_fallback_chunk(ch_paras)
            if not mt_chunk:
                _log_ai_usage(
                    user,
                    feature="brief",
                    prompt_tokens=tot_in_tok,
                    completion_tokens=tot_out_tok,
                    latency_ms=tot_ms,
                    fallback_used=True,
                )
                return {"ok": False, "fallback": True, "reason": str(ch_res.get("error") or "chunk_failed")}
            translated_chunks.append(mt_chunk)
            used_mt_chunk_fallback = True
        done_steps += 1

    full_tr = "\n\n".join(c for c in translated_chunks if c).strip()
    if (not full_tr and not translated_title) or (chunks and not ai_engines_used):
        return {"ok": False, "fallback": True, "reason": "empty_translation"}

    base_eng_lbl = ai_engines_used[-1] if ai_engines_used else LOCAL_AI_MODEL_LABEL
    eng_lbl = f"{base_eng_lbl} + MT Fallback" if (used_mt_chunk_fallback and ai_engines_used) else base_eng_lbl
    payload = {"translated_title": translated_title, "translated_text": full_tr, "engine_label": eng_lbl}
    _save_cached_response(ckey, feature="brief", item_id=item_id or clean_title[:50], payload=payload)
    _log_ai_usage(
        user,
        feature="brief",
        prompt_tokens=tot_in_tok,
        completion_tokens=tot_out_tok,
        latency_ms=tot_ms,
        fallback_used=used_mt_chunk_fallback,
        model_name=eng_lbl,
    )
    return {
        "ok": True,
        "cached": False,
        "translated_title": translated_title,
        "translated_text": full_tr,
        "engine_label": eng_lbl,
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
            "engine_label": "Tier 3 · Deterministic Analytical Engine",
            "report_markdown": "\n".join(lines).strip(),
        }

    access = check_user_ai_access(user, feature="digest")
    if not access["allowed"]:
        return _deterministic_report()

    ctx_lines: List[str] = []
    for idx, it in enumerate(clean_items[:12], 1):
        st_lbl = str(it.get("stream") or "News")
        src = str(it.get("source") or "")
        cat = str(it.get("category") or "")
        tone = str(it.get("tone") or it.get("sentiment") or "Neutral")
        hl = re.sub(r"\s+", " ", str(it.get("headline_en") or it.get("title") or "")).strip()[:140]
        snip = re.sub(r"\s+", " ", str(it.get("summary") or "")).strip()[:150]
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
        _log_ai_usage(user, feature="digest", cached_hit=True, model_name=str(cached.get("engine_label") or LOCAL_AI_MODEL_LABEL))
        return {
            "ok": True,
            "ai_powered": True,
            "cached": True,
            "engine_label": _format_cached_engine_label(cached.get("engine_label")),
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

    res = _call_local_chat_completion(messages, max_tokens=600, temperature=0.2, interactive=True)
    if not res.get("ok") or not res.get("text"):
        _log_ai_usage(user, feature="digest", fallback_used=True)
        return _deterministic_report()

    eng_lbl = _resolve_engine_label(res)
    md_out = res["text"].strip()
    _save_cached_response(ckey, feature="digest", item_id=report_title[:60], payload={"report_markdown": md_out, "engine_label": eng_lbl})
    _log_ai_usage(
        user,
        feature="digest",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        model_name=eng_lbl,
    )
    return {
        "ok": True,
        "ai_powered": True,
        "cached": False,
        "engine_label": eng_lbl,
        "report_markdown": md_out,
    }


def verify_related_articles_with_ai(
    target_headline: str,
    target_brief: str,
    candidates: List[Dict[str, Any]],
    item_id: str = "",
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Stage-2 AI semantic judge for Brief 'Related:' coverage:
    Evaluates a wide-net shortlist (up to 14 bilingual candidates across Nepali portals, English portals,
    and Indian Press) and selects every candidate covering the SAME specific news event or direct follow-up,
    catching paraphrased headlines while filtering out unrelated topic-sharing noise.
    """
    access = check_user_ai_access(user, feature="brief")
    if not access["allowed"]:
        return {"ok": False, "fallback": True, "reason": access["reason"]}

    clean_hl = re.sub(r"\s+", " ", (target_headline or "")).strip()
    clean_br = re.sub(r"\s+", " ", (target_brief or "")).strip()[:280]
    shortlist = [c for c in (candidates or []) if isinstance(c, dict)][:14]
    if not clean_hl or not shortlist:
        return {"ok": False, "fallback": True, "reason": "empty_shortlist"}

    cand_lines: List[str] = []
    cand_fp_parts: List[str] = []
    for idx, c in enumerate(shortlist, 1):
        src = str(c.get("source") or "Outlet").strip()
        c_title = re.sub(r"\s+", " ", str(c.get("title") or "")).strip()[:135]
        c_snip = re.sub(r"\s+", " ", str(c.get("snippet") or "")).strip()[:95]
        line = f"[{idx}] {src}: {c_title}" + (f" — {c_snip}" if c_snip and c_snip != c_title else "")
        cand_lines.append(line)
        cand_fp_parts.append(f"{src}:{c.get('url', '')}")

    ckey = _make_cache_key("related_match_v1", item_id or clean_hl[:45], f"{clean_hl}|{'|'.join(cand_fp_parts)}")
    cached = _get_cached_response(ckey)
    if cached and isinstance(cached.get("matched_ids"), list):
        valid_cached = [
            int(x) - 1
            for x in cached["matched_ids"]
            if isinstance(x, (int, float)) and 1 <= int(x) <= len(shortlist)
        ]
        _log_ai_usage(user, feature="related", cached_hit=True, model_name=str(cached.get("engine_label") or LOCAL_AI_MODEL_LABEL))
        return {
            "ok": True,
            "cached": True,
            "matched_indices": valid_cached,
            "engine_label": _format_cached_engine_label(cached.get("engine_label")),
        }

    messages = [
        {
            "role": "system",
            "content": (
                "You match related news coverage across Nepali and English outlets. "
                "Given a Target Story and numbered Candidate Headlines (which may be in Nepali Devanagari or English), "
                "select ALL candidates that report on the EXACT SAME specific event, announcement, incident, or direct follow-up. "
                "Do NOT select candidates that merely share a general topic, country, or politician on a different event. "
                "Return ONLY valid JSON: {\"matched_ids\": [1, 3]}"
            ),
        },
        {
            "role": "user",
            "content": (
                f"Target Story: {clean_hl}\n"
                + (f"Summary: {clean_br}\n" if clean_br else "")
                + "Candidates:\n"
                + "\n".join(cand_lines)
            ),
        },
    ]

    res = _call_local_chat_completion(messages, max_tokens=85, temperature=0.05, interactive=True)
    if not res.get("ok") or not res.get("text"):
        _log_ai_usage(user, feature="related", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": str(res.get("error") or "ai_unavailable")}

    parsed = _parse_json_object(res["text"])
    if not isinstance(parsed, dict) or not isinstance(parsed.get("matched_ids"), list):
        _log_ai_usage(user, feature="related", fallback_used=True)
        return {"ok": False, "fallback": True, "reason": "invalid_json"}

    seen_idx = set()
    matched_indices: List[int] = []
    for raw_id in parsed["matched_ids"]:
        try:
            idx0 = int(raw_id) - 1
            if 0 <= idx0 < len(shortlist) and idx0 not in seen_idx:
                seen_idx.add(idx0)
                matched_indices.append(idx0)
        except Exception:
            continue

    eng_lbl = _resolve_engine_label(res)
    _save_cached_response(
        ckey,
        feature="related",
        item_id=item_id or clean_hl[:50],
        payload={"matched_ids": [i + 1 for i in matched_indices], "engine_label": eng_lbl},
    )
    _log_ai_usage(
        user,
        feature="related",
        prompt_tokens=res.get("prompt_tokens", 0),
        completion_tokens=res.get("completion_tokens", 0),
        latency_ms=res.get("latency_ms", 0),
        model_name=eng_lbl,
    )
    return {
        "ok": True,
        "cached": False,
        "matched_indices": matched_indices,
        "engine_label": eng_lbl,
    }
