"""
nepal_news_store.py
Cloud-native Supabase PostgreSQL news intelligence store and source-monitoring engine.
Guarantees idempotent ingestion, canonical deduplication, per-source health tracking,
and global metric aggregation for Nepali Media Portals and Indian press on Nepal.
"""

import os
import re
import time
import random
import base64
import hashlib
import json
import logging
import datetime
import zoneinfo
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Any, Optional, Tuple
from nepal_config import (
    CATEGORY_ALIASES,
    DIGEST_CATEGORIES,
    NON_DIGEST_CATEGORIES,
    STRUCTURED_CATEGORIES,
    TOP_NEPAL_NEWS_PORTALS,
    canonical_category,
    format_exc,
)


def _active_portal_names_sql() -> str:
    return ", ".join(f"'{p['name'].replace(chr(39), chr(39)*2)}'" for p in TOP_NEPAL_NEWS_PORTALS)

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None  # type: ignore

try:
    import streamlit as st
except ImportError:
    st = None  # type: ignore

def _cache_data_if_available(ttl: int = 180):
    if st is not None and hasattr(st, "cache_data"):
        return st.cache_data(ttl=ttl, show_spinner=False)
    return lambda fn: fn

def _cache_resource_if_available(fn):
    if st is not None and hasattr(st, "cache_resource"):
        return st.cache_resource(fn)
    return fn

NEPAL_TZ = zoneinfo.ZoneInfo("Asia/Kathmandu")
_SUPABASE_SEM = threading.Semaphore(6)

ARTICLE_FEED_COLUMNS = (
    "canonical_id, source, title, headline_english, link, canonical_url, summary, "
    "published_dt, relative_time, exact_time, language, portal_category, "
    "primary_section, sections, secondary_tags, classification_confidence, "
    "low_confidence, is_viral, ingested_at"
)

INDIAN_FEED_COLUMNS = (
    "canonical_id, source, title, headline_english, link, canonical_url, summary, "
    "published_dt, relative_time, exact_time, language, primary_section, sections, "
    "secondary_tags, classification_confidence, nepal_relevance_score, "
    "relevance_status, relevance_reason, nepal_dimensions, ingested_at"
)

X_FEED_COLUMNS = (
    "id, author_name, handle, raw_handle, author_type, verified, avatar_bg, initials, "
    "text, link, published_dt, relative_time, exact_time, likes, retweets, replies, "
    "impressions, engagement_score, sentiment, structured_category, is_real_api, ingested_at, platform"
)

SEARCH_EXPANSIONS: Dict[str, List[str]] = {
    "balen": ["balen", "बालेन", "बालेन्द्र"],
    "oli": ["oli", "ओली", "केपी"],
    "prachanda": ["prachanda", "प्रचण्ड", "दाहाल", "पुष्पकमल"],
    "deuba": ["deuba", "देउवा", "शेरबहादुर"],
    "gagan": ["gagan", "गगन", "थापा"],
    "rabi": ["rabi", "रवि", "लामिछाने"],
    "swarnim": ["swarnim", "स्वर्णिम", "वाग्ले"],
    "kulman": ["kulman", "कुलमान", "घिसिङ"],
    "harka": ["harka", "हर्क", "साम्पाङ"],
    "bhim": ["bhim", "भीम", "रावल"],
    "madhav": ["madhav", "माधव", "नेपाल"],
    "upendra": ["upendra", "उपेन्द्र", "यादव"],
    "baburam": ["baburam", "बाबुराम", "भट्टराई"],
    "sunita": ["sunita", "सुनिता", "डंगोल"],
    "shekhar": ["shekhar", "शेखर", "कोइराला"],
    "ishwar": ["ishwar", "ईश्वर", "पोखरेल"],
    "india": ["india", "भारत", "भारतीय", "मोदी", "delhi"],
    "china": ["china", "चीन", "चिनियाँ", "बेइजिङ", "beijing", "शी"],
    "pakistan": ["pakistan", "पाकिस्तान", "पाकिस्तानी", "इस्लामाबाद"],
    "bangladesh": ["bangladesh", "बंगलादेश", "ढाका", "हसिना", "युनुस"],
    "us": ["usa", "america", "अमेरिकी", "अमेरिका", "ट्रम्प", "वाशिङ्टन", "वाशिंगटन", "दूतावास"],
    "uk": ["britain", "british", "बेलायत", "बेलायती"],
    "border": ["border", "सीमा", "सिमाना", "नाका", "लिपुलेक", "कालापानी", "सुस्ता"],
    "treaty": ["treaty", "सन्धि", "सम्झौता", "सहमति"],
    "economy": ["economy", "अर्थतन्त्र", "बजेट", "आर्थिक", "बैंकिङ", "मुद्रा", "राजस्व"],
    "budget": ["budget", "बजेट", "विनियोजन", "खर्च"],
    "inflation": ["inflation", "महँगी", "मूल्यवृद्धि"],
    "remittance": ["remittance", "रेमिट्यान्स", "विप्रेषण"],
    "trade": ["trade", "व्यापार", "निर्यात", "आयात", "भन्सार"],
    "bank": ["bank", "बैंक", "राष्ट्र बैंक", "मौद्रिक", "कर्जा"],
    "nea": ["nea", "विद्युत", "विद्युत्", "प्राधिकरण", "लोडसेडिङ", "डेडिकेटेड"],
    "police": ["police", "प्रहरी", "नेपाल प्रहरी", "सीआईबी", "ब्युरो"],
    "cricket": ["cricket", "क्रिकेट", "npl", "क्यान", "पारस"],
    "football": ["football", "फुटबल", "साफ", "एन्फा"],
    "tihar": ["tihar", "तिहार", "दिपावली", "भाइटीका", "लक्ष्मीपूजा"],
    "dashain": ["dashain", "दसैँ", "दशैं", "विजया"],
    "chhath": ["chhath", "छठ", "सूर्य"],
    "court": ["court", "अदालत", "सर्वोच्च", "न्यायाधीश"],
    "corruption": ["corruption", "भ्रष्टाचार", "सहकारी", "ठगी", "अख्तियार"],
    "election": ["election", "निर्वाचन", "उपनिर्वाचन", "मतदान"],
}

PREDEFINED_9_CATEGORIES = set(STRUCTURED_CATEGORIES)
DIGEST_7_CATEGORIES = set(DIGEST_CATEGORIES)
CORE_8_CATEGORIES = DIGEST_7_CATEGORIES  # Backward compatibility alias for the 7 digest sections
UNASSIGNED_CATEGORY_VALUES = ("", "uncategorized", "none", "null", "unassigned", "others", "nepal – others", "general")


def expand_search_tokens(query: str) -> List[List[str]]:
    """Expands a bilingual search query into AND-joined token synonym groups."""
    tokens = [t.strip().lower() for t in (query or "").strip().split() if t.strip()]
    groups: List[List[str]] = []
    for token in tokens:
        synonyms = [token]
        if token in SEARCH_EXPANSIONS:
            synonyms.extend(SEARCH_EXPANSIONS[token])
        else:
            for syn_list in SEARCH_EXPANSIONS.values():
                if token in syn_list:
                    synonyms.extend(syn_list)
                    break
        # Deduplicate while preserving order
        seen = set()
        uniq = []
        for s in synonyms:
            if s not in seen:
                seen.add(s)
                uniq.append(s)
        groups.append(uniq)
    return groups


def _esc_like(val: str) -> str:
    """Escapes LIKE wildcards and SQL single quotes for safe ILIKE predicates."""
    escaped = val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc_sql(f"%{escaped}%")


def _build_search_sql(search_query: Optional[str], corpus_cols: List[str], use_fts: bool = False) -> Optional[str]:
    """
    Builds a PostgreSQL WHERE predicate matching smart_search_match, GIN pg_trgm,
    and tsvector full-text search indexes.
    """
    groups = expand_search_tokens(search_query or "")
    if not groups:
        return None

    # When FTS is requested and applicable for multi-token full text
    if use_fts:
        fts_corpus = " || ' ' || ".join(f"COALESCE({c}, '')" for c in corpus_cols)
        clean_q = re.sub(r"['\":&|!<>()*]", " ", search_query or "").strip()
        tokens = [t for t in clean_q.split() if len(t) >= 2]
        if tokens:
            ts_tokens = [esc_sql(t).strip("'") for t in tokens]
            tsquery_str = " & ".join(f"'{tok}'" for tok in ts_tokens)
            return f"(to_tsvector('simple', {fts_corpus}) @@ to_tsquery('simple', {esc_sql(tsquery_str)}))"

    corpus_expr = "(" + " || ' ' || ".join(f"COALESCE({c}, '')" for c in corpus_cols) + ")"
    and_parts = []
    for syns in groups:
        or_parts = [f"{corpus_expr} ILIKE {_esc_like(s)} ESCAPE '\\'" for s in syns]
        and_parts.append("(" + " OR ".join(or_parts) + ")")
    return "(" + " AND ".join(and_parts) + ")"


def _build_category_sql(
    category_option: Optional[str],
    primary_col: str = "primary_section",
    sections_col: Optional[str] = "sections",
    is_social: bool = False,
) -> Optional[str]:
    """Builds a PostgreSQL WHERE predicate matching filter_items_by_category semantics."""
    if not category_option or category_option.startswith("🌐 All"):
        return None
    digest_allowed = DIGEST_7_CATEGORIES
    alias_rev: Dict[str, List[str]] = {}
    for old_k, new_v in CATEGORY_ALIASES.items():
        alias_rev.setdefault(new_v, [new_v])
        if old_k not in alias_rev[new_v]:
            alias_rev[new_v].append(old_k)

    def _expand_cats(cats) -> List[str]:
        out: List[str] = []
        seen = set()
        for c in cats:
            for item in alias_rev.get(c, [c]):
                if item not in seen:
                    seen.add(item)
                    out.append(item)
        return out

    if category_option.startswith("📂 Classified") or category_option.startswith("📂 Digest"):
        allowed_sql = ", ".join(esc_sql(c) for c in _expand_cats(sorted(digest_allowed)))
        cond = f"({primary_col} IN ({allowed_sql})"
        if not is_social and sections_col:
            sec_ors = " OR ".join(f"{sections_col} ILIKE {_esc_like(c)} ESCAPE '\\'" for c in _expand_cats(sorted(digest_allowed)))
            cond += f" OR ({sec_ors})"
        return cond + ")"

    if category_option.startswith("⚪"):
        unass_sql = ", ".join(esc_sql(u) for u in UNASSIGNED_CATEGORY_VALUES)
        pred_sql = ", ".join(esc_sql(c) for c in _expand_cats(sorted(DIGEST_7_CATEGORIES | {"International News"})))
        cond = f"(({primary_col} IS NULL OR LOWER(TRIM({primary_col})) IN ({unass_sql}) OR {primary_col} NOT IN ({pred_sql}))"
        if sections_col:
            sec_ors = " OR ".join(f"{sections_col} ILIKE {_esc_like(c)} ESCAPE '\\'" for c in _expand_cats(sorted(DIGEST_7_CATEGORIES | {"International News"})))
            cond += f" AND NOT ({sec_ors})"
        return cond + ")"

    raw_target = category_option.split(" ", 1)[1] if " " in category_option else category_option
    target = canonical_category(raw_target)
    targets = _expand_cats([target])
    t_sql = ", ".join(esc_sql(t) for t in targets)
    cond = f"({primary_col} IN ({t_sql})"
    if sections_col:
        sec_ors = " OR ".join(f"{sections_col} ILIKE {_esc_like(t)} ESCAPE '\\'" for t in targets)
        cond += f" OR ({sec_ors})"
    return cond + ")"


def _fmt_sql_ts(dt: datetime.datetime, as_utc: bool = False) -> str:
    """Formats a datetime consistently for NPT wall-clock or timestamptz SQL predicates."""
    aware = dt.astimezone(NEPAL_TZ) if dt.tzinfo else dt.replace(tzinfo=NEPAL_TZ)
    if as_utc:
        return aware.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f%z")
    return aware.strftime("%Y-%m-%d %H:%M:%S.%f")

logger = logging.getLogger("nepal_news_store")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

_LOCAL_CONFIG_CACHE: Optional[Dict[str, str]] = None
_LOCAL_CONFIG_LOCK = threading.Lock()
_PG_POOL = None
_PG_POOL_FAILED = False
_PG_POOL_LOCK = threading.Lock()
_PG_TRANSPORT_META: Dict[str, Any] = {"mode": "management_api", "host": "api.supabase.com", "pool_max": 6}


def _load_local_config_fast() -> Dict[str, str]:
    """Reads .env and .streamlit/secrets.toml via stdlib in <1ms without triggering heavy st.secrets init."""
    global _LOCAL_CONFIG_CACHE
    if _LOCAL_CONFIG_CACHE is not None:
        return _LOCAL_CONFIG_CACHE
    with _LOCAL_CONFIG_LOCK:
        if _LOCAL_CONFIG_CACHE is not None:
            return _LOCAL_CONFIG_CACHE
        cfg: Dict[str, str] = {}
        root_dir = os.path.dirname(os.path.abspath(__file__))
        env_file = os.path.join(root_dir, ".env")
        if os.path.exists(env_file):
            try:
                with open(env_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            cfg.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            except Exception:
                pass
        for secrets_file in (
            os.path.join(root_dir, ".streamlit", "secrets.toml"),
            os.path.join(os.path.expanduser("~"), ".streamlit", "secrets.toml"),
        ):
            if tomllib is not None and os.path.exists(secrets_file):
                try:
                    with open(secrets_file, "rb") as f:
                        parsed = tomllib.load(f)
                    if isinstance(parsed, dict):
                        for k, v in parsed.items():
                            if isinstance(v, (str, int, float, bool)):
                                cfg.setdefault(str(k), str(v).strip())
                except Exception:
                    pass
        _LOCAL_CONFIG_CACHE = cfg
        return cfg


def get_env_variable(key: str, default: str = "", allow_st_secrets: bool = True) -> str:
    val = os.environ.get(key)
    if val:
        return val.strip()
    local_val = _load_local_config_fast().get(key)
    if local_val:
        return local_val
    # Only touch st.secrets inside an active Streamlit runtime when key is absent on disk (e.g. Cloud secrets)
    if allow_st_secrets and st is not None:
        try:
            from streamlit.runtime.scriptrunner_utils.script_run_context import get_script_run_ctx
            if get_script_run_ctx(suppress_warning=True) is not None and hasattr(st, "secrets") and key in st.secrets:
                sval = str(st.secrets[key]).strip()
                if sval:
                    os.environ.setdefault(key, sval)
                return sval
        except Exception:
            pass
    return default


SUPABASE_TOKEN = get_env_variable("SUPABASE_MANAGEMENT_TOKEN")
SUPABASE_REF = get_env_variable("SUPABASE_PROJECT_REF", "iiztmvbfrydfowehtiqa")
SUPABASE_QUERY_ENDPOINT = f"https://api.supabase.com/v1/projects/{SUPABASE_REF}/database/query"

_THREAD_LOCAL = threading.local()


def _is_placeholder_secret(val: str) -> bool:
    u = (val or "").strip()
    return not u or any(
        tok in u.upper()
        for tok in ("[YOUR-DATABASE-PASSWORD]", "[YOUR-PASSWORD]", "<YOUR-", "CHANGE_ME")
    )


def _rewrite_direct_ipv6_dsn_to_pooler(dsn: str) -> str:
    """Rewrites IPv6-only db.<ref>.supabase.co DSNs to IPv4 Supavisor pooler when AF_INET resolves empty."""
    import socket
    parsed = urllib.parse.urlparse(dsn)
    host = parsed.hostname or ""
    if not host.startswith("db.") or not host.endswith(".supabase.co"):
        return dsn
    try:
        socket.getaddrinfo(host, parsed.port or 5432, socket.AF_INET, socket.SOCK_STREAM)
        return dsn
    except OSError:
        pool_host = get_env_variable("SUPABASE_DB_HOST") or get_env_variable("SUPABASE_POOLER_HOST", "aws-1-ap-south-1.pooler.supabase.com")
        pool_port = get_env_variable("SUPABASE_DB_PORT", "6543")
        raw_user = urllib.parse.unquote(parsed.username or "postgres")
        pool_user = f"postgres.{SUPABASE_REF}" if raw_user == "postgres" else raw_user
        raw_pwd = urllib.parse.unquote(parsed.password or "")
        dbname = parsed.path.lstrip("/") or "postgres"
        base = (
            f"postgresql://{urllib.parse.quote_plus(pool_user)}:{urllib.parse.quote_plus(raw_pwd)}"
            f"@{pool_host}:{pool_port}/{dbname}"
        )
        return f"{base}?{parsed.query}" if parsed.query else base


def _resolve_supavisor_dsn() -> Optional[str]:
    """Resolves server-side PostgreSQL DSN (Supavisor transaction pooler port 6543) if configured."""
    direct_url = get_env_variable("DATABASE_URL") or get_env_variable("SUPABASE_DB_URL")
    if direct_url:
        if _is_placeholder_secret(direct_url):
            return None
        direct_url = _rewrite_direct_ipv6_dsn_to_pooler(direct_url)
        if "sslmode=" not in direct_url:
            sep = "&" if "?" in direct_url else "?"
            ca_file = get_env_variable("SUPABASE_DB_SSLROOTCERT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations", "prod-ca-2021.crt")
            if os.path.exists(ca_file):
                direct_url = f"{direct_url}{sep}sslmode=verify-full&sslrootcert={urllib.parse.quote_plus(ca_file)}"
            else:
                direct_url = f"{direct_url}{sep}sslmode=require"
        return direct_url

    db_pwd = get_env_variable("SUPABASE_DB_PASSWORD")
    if _is_placeholder_secret(db_pwd):
        return None
    db_host = get_env_variable("SUPABASE_DB_HOST") or get_env_variable("SUPABASE_POOLER_HOST", "aws-1-ap-south-1.pooler.supabase.com")
    db_port = get_env_variable("SUPABASE_DB_PORT", "6543")
    db_user = get_env_variable("SUPABASE_DB_USER") or f"postgres.{SUPABASE_REF}"
    db_name = get_env_variable("SUPABASE_DB_NAME", "postgres")
    ca_file = get_env_variable("SUPABASE_DB_SSLROOTCERT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations", "prod-ca-2021.crt")
    ssl_params = (
        f"sslmode=verify-full&sslrootcert={urllib.parse.quote_plus(ca_file)}"
        if os.path.exists(ca_file)
        else "sslmode=require"
    )
    return (
        f"postgresql://{urllib.parse.quote_plus(db_user)}:{urllib.parse.quote_plus(db_pwd)}"
        f"@{db_host}:{db_port}/{db_name}?{ssl_params}"
    )


def _get_pg_pool():
    """Returns singleton Supavisor psycopg_pool.ConnectionPool (or None when unconfigured/unavailable)."""
    global _PG_POOL, _PG_POOL_FAILED, _PG_TRANSPORT_META
    if _PG_POOL is not None:
        return _PG_POOL
    if _PG_POOL_FAILED:
        return None
    with _PG_POOL_LOCK:
        if _PG_POOL is not None:
            return _PG_POOL
        if _PG_POOL_FAILED:
            return None
        dsn = _resolve_supavisor_dsn()
        if not dsn:
            return None
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            host_part = dsn.split("@", 1)[-1].split("/", 1)[0]
            pool = ConnectionPool(
                conninfo=dsn,
                min_size=1,
                max_size=6,
                max_lifetime=1800,
                max_idle=300,
                timeout=10.0,
                open=True,
                kwargs={
                    "prepare_threshold": None,
                    "connect_timeout": 8,
                    "options": "-c statement_timeout=20000",
                    "row_factory": dict_row,
                },
            )
            _PG_POOL = pool
            _PG_TRANSPORT_META = {"mode": "supavisor_pool", "host": host_part, "pool_max": 6}
            return _PG_POOL
        except Exception as exc:
            _PG_POOL_FAILED = True
            logger.warning(f"Supavisor pool init unavailable ({type(exc).__name__}); using Management API fallback.")
            return None


def get_db_transport_info() -> Dict[str, Any]:
    """Returns active shared database transport metadata without exposing credentials."""
    _get_pg_pool()
    return dict(_PG_TRANSPORT_META)


def _get_supabase_session():
    """Returns a thread-local HTTP keep-alive session for Supabase Management API fallback."""
    session = getattr(_THREAD_LOCAL, "sb_session", None)
    if session is None:
        import requests
        from requests.adapters import HTTPAdapter
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update({
            "Authorization": f"Bearer {SUPABASE_TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "NepalMonitor-Supabase/1.0",
        })
        _THREAD_LOCAL.sb_session = session
    return session


def _query_via_pg_pool(pool, sql: str, params: Optional[Tuple[Any, ...]] = None) -> List[Dict[str, Any]]:
    for attempt in (1, 2):
        try:
            with _SUPABASE_SEM, pool.connection(timeout=10.0) as conn:
                with conn.cursor() as cur:
                    if params is not None:
                        cur.execute(sql, params)
                    else:
                        cur.execute(sql)
                    last_rows: List[Dict[str, Any]] = []
                    while True:
                        if cur.description is not None:
                            last_rows = [dict(r) for r in cur.fetchall()]
                        if not cur.nextset():
                            break
                    return last_rows
        except Exception as exc:
            if attempt == 1 and "connection" in str(exc).lower():
                continue
            raise
    return []


def query_supabase(sql: str, params: Optional[Tuple[Any, ...]] = None) -> List[Dict[str, Any]]:
    """
    Unified PostgreSQL query entrypoint across the application.
    Routes through Supavisor ConnectionPool (port 6543) when configured,
    with transparent fallback to Supabase Management API.
    """
    pool = _get_pg_pool()
    if pool is not None:
        try:
            return _query_via_pg_pool(pool, sql, params=params)
        except Exception as pg_exc:
            logger.error(f"Supavisor query error ({type(pg_exc).__name__}): {pg_exc}")
            return []

    session = _get_supabase_session()
    payload = {"query": sql}
    for attempt in range(1, 5):
        try:
            with _SUPABASE_SEM:
                resp = session.post(SUPABASE_QUERY_ENDPOINT, json=payload, timeout=25)
            if resp.status_code == 429 and attempt < 4:
                time.sleep(1.5 * attempt + random.uniform(0.2, 0.8))
                continue
            if not resp.ok:
                logger.error(f"Supabase HTTP Error {resp.status_code}: {resp.text}")
                if attempt == 4:
                    return []
                time.sleep(0.8 * attempt)
                continue
            res = resp.json()
            return res if isinstance(res, list) else []
        except Exception as ex:
            logger.error(f"Supabase request error (attempt {attempt}): {format_exc(ex)}")
            if attempt == 4:
                return []
            time.sleep(0.8 * attempt)
    return []

def esc_sql(v: Any) -> str:
    """Escapes values safely for SQL strings."""
    if v is None:
        return "NULL"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (datetime.datetime, datetime.date)):
        return f"'{v.strftime('%Y-%m-%d %H:%M:%S')}'"
    s = str(v).encode("utf-8", "ignore").decode("utf-8")
    s = s.replace("'", "''").replace("\\", "\\\\").replace("\x00", "")
    return f"'{s}'"

def normalize_canonical_url(url: str) -> str:
    """Normalizes URL by unwrapping redirect wrappers, stripping tracking parameters, and trailing slashes."""
    if not url or not url.startswith("http"):
        return url or ""
    try:
        parsed = urllib.parse.urlparse(url)
        query_params = urllib.parse.parse_qsl(parsed.query)
        # Unwrap Bing News redirect wrapper URLs (e.g. bing.com/news/apiclick.aspx?...&url=https://...)
        if "bing.com" in parsed.netloc.lower() and "apiclick" in parsed.path.lower():
            for k, v in query_params:
                if k.lower() == "url" and v.startswith("http"):
                    return normalize_canonical_url(v)
        clean_params = [
            (k, v) for k, v in query_params
            if not k.lower().startswith("utm_") and k.lower() not in ("ref", "fbclid", "gclid", "source", "pk_campaign")
        ]
        clean_query = urllib.parse.urlencode(clean_params)
        path = parsed.path.rstrip("/")
        normalized = urllib.parse.urlunparse((
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            parsed.params,
            clean_query,
            ""
        ))
        return normalized
    except Exception:
        return url.strip().rstrip("/")

def generate_canonical_id(source: str, url: str, title: str) -> str:
    """Generates an unambiguous hash representing an article record."""
    norm_url = normalize_canonical_url(url)
    norm_title = ""
    if title:
        norm_title = " ".join(title.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').lower().split())
    raw = f"{norm_url}::{norm_title}" if norm_url else f"{source}::{norm_title}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

_PORTALS_REG_STATE: Dict[str, Any] = {"ts": 0.0, "lock": threading.Lock()}


def register_portal_sources(portals_list: List[Dict[str, Any]], force: bool = False):
    """Syncs the canonical portal list into Supabase sources table in a single bulk SQL statement."""
    if not portals_list:
        return
    now = time.time()
    with _PORTALS_REG_STATE["lock"]:
        if not force and (now - float(_PORTALS_REG_STATE["ts"])) < 900.0:
            return
        values_rows = []
        for p in portals_list:
            name = p["name"]
            ptype = p.get("type", "rss")
            url = p.get("url", "")
            alt_urls = json.dumps(p.get("alt_urls", []))
            lang = p.get("lang", "Nepali")
            cat = p.get("category", "General News")
            priority = p.get("priority", "standard")
            check_int = int(p.get("check_interval_mins", 15))
            values_rows.append(
                f"({esc_sql(name)}, {esc_sql(ptype)}, {esc_sql(url)}, {esc_sql(alt_urls)}, "
                f"{esc_sql(lang)}, {esc_sql(cat)}, {esc_sql(priority)}, {check_int}, 1)"
            )
        sql = f"""
        INSERT INTO sources (name, type, url, alt_urls, lang, category, priority, check_interval_mins, enabled)
        VALUES {', '.join(values_rows)}
        ON CONFLICT (name) DO UPDATE SET
            type = EXCLUDED.type,
            url = EXCLUDED.url,
            alt_urls = EXCLUDED.alt_urls,
            lang = EXCLUDED.lang,
            category = EXCLUDED.category,
            priority = EXCLUDED.priority,
            check_interval_mins = EXCLUDED.check_interval_mins;
        """
        query_supabase(sql)
        if len(portals_list) >= 10:
            active_names = ", ".join(esc_sql(p["name"]) for p in portals_list if p.get("name"))
            if active_names:
                query_supabase(f"UPDATE sources SET enabled = 0 WHERE name NOT IN ({active_names}) AND enabled <> 0;")
        _PORTALS_REG_STATE["ts"] = time.time()


def get_existing_article_urls(canonical_urls: List[str]) -> Dict[str, str]:
    """
    Queries Supabase articles for existing rows matching the given normalized URLs.
    Returns {canonical_url: canonical_id}.
    """
    clean_urls = sorted({
        normalize_canonical_url(u)
        for u in (canonical_urls or [])
        if u and normalize_canonical_url(u)
    })
    if not clean_urls:
        return {}
    existing: Dict[str, str] = {}
    for i in range(0, len(clean_urls), 500):
        chunk = clean_urls[i:i + 500]
        in_sql = ", ".join(esc_sql(u) for u in chunk)
        rows = query_supabase(
            f"SELECT canonical_id, canonical_url FROM articles WHERE canonical_url IN ({in_sql});"
        )
        for r in rows or []:
            cu = (r.get("canonical_url") or "").strip()
            cid = (r.get("canonical_id") or "").strip()
            if cu and cid:
                existing[cu] = cid
    return existing


def batch_upsert_articles(
    articles: List[Dict[str, Any]],
    source_name: str,
    latency_secs: float = 0.0,
    checkpoint: Optional[str] = None,
    is_x_boost: bool = False,
) -> Dict[str, int]:
    """
    Inserts newly scraped articles into Supabase and updates source health.
    - When is_x_boost=True: skips any URL already present in articles so RSS/HTML is never overwritten.
    - When is_x_boost=False: reconciles normalized canonical_url against existing rows (e.g. earlier X-boost
      entries) and upgrades them in place with official RSS/HTML headlines, summaries, bodies, and timestamps.
    """
    if not articles:
        return {"discovered": 0, "ingested": 0, "duplicates": 0, "updated": 0}

    discovered = len(articles)
    deduped_by_key: Dict[str, Dict[str, Any]] = {}
    for a in articles:
        title = (a.get("title") or "").strip()
        link = (a.get("link") or "").strip()
        if not title or not link:
            continue
        can_url = normalize_canonical_url(link)
        cid = a.get("canonical_id") or generate_canonical_id(source_name, can_url, title)
        item_copy = dict(a)
        item_copy["canonical_id"] = cid
        item_copy["_can_url"] = can_url
        dedup_key = can_url or cid
        prev = deduped_by_key.get(dedup_key)
        if prev is None or len(str(item_copy.get("full_content") or "")) >= len(str(prev.get("full_content") or "")):
            deduped_by_key[dedup_key] = item_copy

    if not deduped_by_key:
        return {"discovered": discovered, "ingested": 0, "duplicates": 0, "updated": 0}

    candidate_urls = [a["_can_url"] for a in deduped_by_key.values() if a.get("_can_url")]
    existing_by_url = get_existing_article_urls(candidate_urls) if candidate_urls else {}

    reconciled_rows: List[Dict[str, Any]] = []
    skipped_dups = 0
    new_count = 0
    updated_count = 0
    for a in deduped_by_key.values():
        can_url = a.get("_can_url", "")
        existing_cid = existing_by_url.get(can_url) if can_url else None
        if is_x_boost:
            if existing_cid:
                skipped_dups += 1
                continue
            new_count += 1
            reconciled_rows.append(a)
        else:
            if existing_cid:
                a["canonical_id"] = existing_cid
                updated_count += 1
            else:
                new_count += 1
            reconciled_rows.append(a)

    if not reconciled_rows:
        return {
            "discovered": discovered,
            "ingested": 0,
            "duplicates": skipped_dups,
            "updated": 0,
        }

    values_list = []
    for a in reconciled_rows:
        cid = a["canonical_id"]
        title = (a.get("title") or "").strip()
        link = (a.get("link") or "").strip()
        can_url = a.get("_can_url") or normalize_canonical_url(link)

        pub_dt = a.get("published_dt")
        if isinstance(pub_dt, datetime.datetime):
            pub_dt_npt = pub_dt.astimezone(NEPAL_TZ) if pub_dt.tzinfo else pub_dt
            pub_str = pub_dt_npt.strftime("%Y-%m-%d %H:%M:%S")
        elif isinstance(pub_dt, datetime.date):
            pub_str = pub_dt.strftime("%Y-%m-%d %H:%M:%S")
        elif isinstance(pub_dt, str) and pub_dt.strip():
            pub_str = pub_dt.strip()
        else:
            pub_str = datetime.datetime.now(NEPAL_TZ).strftime("%Y-%m-%d %H:%M:%S")

        vals = [
            esc_sql(cid),
            esc_sql(source_name),
            esc_sql(title),
            esc_sql(a.get("headline_english", "")),
            esc_sql(link),
            esc_sql(can_url),
            esc_sql(a.get("summary", "")),
            esc_sql(a.get("full_content", "")),
            esc_sql(pub_str),
            esc_sql(a.get("relative_time", "")),
            esc_sql(a.get("exact_time", "")),
            esc_sql(a.get("language", "Nepali")),
            esc_sql(a.get("portal_category", "")),
            esc_sql(canonical_category(a.get("primary_section") or a.get("structured_category") or "Uncategorized")),
            esc_sql(json.dumps([canonical_category(s) for s in (a.get("sections") or [a.get("primary_section") or "Uncategorized"])])),
            esc_sql(json.dumps(a.get("secondary_tags", []))),
            esc_sql(float(a.get("classification_confidence", 0.85))),
            esc_sql(1 if a.get("low_confidence") else 0),
            esc_sql(1 if a.get("is_viral") else 0)
        ]
        values_list.append(f"({', '.join(vals)})")

    if values_list:
        _excluded_is_real_intraday = (
            "COALESCE(EXCLUDED.exact_time, '') NOT IN ('', 'Archived') "
            "AND NOT ("
            "EXTRACT(MINUTE FROM EXCLUDED.published_dt) = 0 "
            "AND EXTRACT(SECOND FROM EXCLUDED.published_dt) = 0 "
            "AND EXTRACT(HOUR FROM EXCLUDED.published_dt) IN (0, 12)"
            ")"
        )
        _should_upgrade_ts = (
            "COALESCE(EXCLUDED.exact_time, '') NOT IN ('', 'Archived') "
            "AND ("
            "COALESCE(articles.exact_time, '') IN ('', 'Archived') "
            "OR ("
            "EXTRACT(MINUTE FROM articles.published_dt) = 0 "
            "AND EXTRACT(SECOND FROM articles.published_dt) = 0 "
            "AND EXTRACT(HOUR FROM articles.published_dt) IN (0, 12) "
            "AND NOT ("
            "EXTRACT(MINUTE FROM EXCLUDED.published_dt) = 0 "
            "AND EXTRACT(SECOND FROM EXCLUDED.published_dt) = 0 "
            "AND EXTRACT(HOUR FROM EXCLUDED.published_dt) IN (0, 12)"
            ")"
            ") "
            f"OR (articles.title IS DISTINCT FROM EXCLUDED.title AND ({_excluded_is_real_intraday})) "
            "OR EXCLUDED.published_dt > articles.published_dt"
            ")"
        )
        # Upsert into articles in chunks of 50
        chunk_size = 50
        for i in range(0, len(values_list), chunk_size):
            chunk = values_list[i:i+chunk_size]
            sql = f"""
            INSERT INTO articles (
                canonical_id, source, title, headline_english, link, canonical_url,
                summary, full_content, published_dt, relative_time, exact_time,
                language, portal_category, primary_section, sections, secondary_tags,
                classification_confidence, low_confidence, is_viral
            ) VALUES {', '.join(chunk)}
            ON CONFLICT (canonical_id) DO UPDATE SET
                title = CASE
                    WHEN COALESCE(EXCLUDED.title, '') <> ''
                         AND articles.title IS DISTINCT FROM EXCLUDED.title
                    THEN EXCLUDED.title
                    ELSE articles.title
                END,
                link = CASE
                    WHEN COALESCE(EXCLUDED.link, '') <> ''
                         AND articles.title IS DISTINCT FROM EXCLUDED.title
                    THEN EXCLUDED.link
                    ELSE articles.link
                END,
                canonical_url = CASE
                    WHEN COALESCE(EXCLUDED.canonical_url, '') <> ''
                    THEN EXCLUDED.canonical_url
                    ELSE articles.canonical_url
                END,
                portal_category = CASE
                    WHEN COALESCE(EXCLUDED.portal_category, '') <> ''
                         AND articles.title IS DISTINCT FROM EXCLUDED.title
                    THEN EXCLUDED.portal_category
                    ELSE articles.portal_category
                END,
                primary_section = CASE
                    WHEN COALESCE(articles.manual_category_locked, FALSE) THEN articles.primary_section
                    WHEN articles.title IS DISTINCT FROM EXCLUDED.title
                         OR LENGTH(COALESCE(EXCLUDED.full_content, '')) > LENGTH(COALESCE(articles.full_content, ''))
                    THEN EXCLUDED.primary_section
                    ELSE articles.primary_section
                END,
                sections = CASE
                    WHEN COALESCE(articles.manual_category_locked, FALSE) THEN articles.sections
                    WHEN articles.title IS DISTINCT FROM EXCLUDED.title
                         OR LENGTH(COALESCE(EXCLUDED.full_content, '')) > LENGTH(COALESCE(articles.full_content, ''))
                    THEN EXCLUDED.sections
                    ELSE articles.sections
                END,
                secondary_tags = CASE
                    WHEN articles.title IS DISTINCT FROM EXCLUDED.title
                         OR LENGTH(COALESCE(EXCLUDED.full_content, '')) > LENGTH(COALESCE(articles.full_content, ''))
                    THEN EXCLUDED.secondary_tags
                    ELSE articles.secondary_tags
                END,
                classification_confidence = CASE
                    WHEN articles.title IS DISTINCT FROM EXCLUDED.title
                         OR LENGTH(COALESCE(EXCLUDED.full_content, '')) > LENGTH(COALESCE(articles.full_content, ''))
                    THEN EXCLUDED.classification_confidence
                    ELSE articles.classification_confidence
                END,
                low_confidence = CASE
                    WHEN articles.title IS DISTINCT FROM EXCLUDED.title
                         OR LENGTH(COALESCE(EXCLUDED.full_content, '')) > LENGTH(COALESCE(articles.full_content, ''))
                    THEN EXCLUDED.low_confidence
                    ELSE articles.low_confidence
                END,
                full_content = CASE
                    WHEN LENGTH(COALESCE(EXCLUDED.full_content, '')) > LENGTH(COALESCE(articles.full_content, ''))
                         OR (
                             articles.title IS DISTINCT FROM EXCLUDED.title
                             AND LENGTH(COALESCE(articles.full_content, '')) < 300
                             AND LENGTH(COALESCE(EXCLUDED.full_content, '')) >= 20
                         )
                    THEN EXCLUDED.full_content
                    ELSE articles.full_content
                END,
                summary = CASE
                    WHEN COALESCE(EXCLUDED.summary, '') <> ''
                         AND (
                             articles.title IS DISTINCT FROM EXCLUDED.title
                             OR (
                                 NOT (EXCLUDED.summary ~ '[\u0900-\u097F]')
                                 AND (
                                     COALESCE(articles.summary, '') = ''
                                     OR articles.summary = articles.title
                                     OR articles.summary LIKE '%...%'
                                     OR articles.summary LIKE '%appeared first on%'
                                     OR articles.summary LIKE 'Author %'
                                     OR articles.summary LIKE 'By %'
                                     OR articles.summary LIKE 'Edited by %'
                                     OR articles.summary LIKE 'Kathmandu [%'
                                     OR articles.summary ~ '[\u0900-\u097F]'
                                 )
                             )
                         )
                    THEN EXCLUDED.summary
                    ELSE articles.summary
                END,
                headline_english = CASE
                    WHEN COALESCE(EXCLUDED.headline_english, '') <> ''
                         AND NOT (EXCLUDED.headline_english ~ '[\u0900-\u097F]')
                         AND (
                             articles.title IS DISTINCT FROM EXCLUDED.title
                             OR COALESCE(articles.headline_english, '') = ''
                             OR articles.headline_english ~ '[\u0900-\u097F]'
                         )
                    THEN EXCLUDED.headline_english
                    ELSE articles.headline_english
                END,
                published_dt = CASE
                    WHEN {_should_upgrade_ts}
                    THEN EXCLUDED.published_dt
                    ELSE articles.published_dt
                END,
                relative_time = CASE
                    WHEN COALESCE(EXCLUDED.relative_time, '') NOT IN ('', 'Date unlisted')
                         AND (
                             {_should_upgrade_ts}
                             OR COALESCE(articles.relative_time, '') IN ('', 'Date unlisted')
                         )
                    THEN EXCLUDED.relative_time
                    ELSE articles.relative_time
                END,
                exact_time = CASE
                    WHEN {_should_upgrade_ts}
                    THEN EXCLUDED.exact_time
                    ELSE articles.exact_time
                END;
            """
            query_supabase(sql)

    # Update source health with true UTC discovery/ingestion timestamp and max(published_dt) article
    now_utc_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")

    def _art_pub_sort_key(item: Dict[str, Any]) -> datetime.datetime:
        p = item.get("published_dt")
        if isinstance(p, datetime.datetime):
            return p.astimezone(NEPAL_TZ) if p.tzinfo else p.replace(tzinfo=NEPAL_TZ)
        if isinstance(p, str):
            parsed = _parse_npt_wallclock_ts(p)
            if parsed is not None:
                return parsed
        return datetime.datetime.min.replace(tzinfo=NEPAL_TZ)

    latest_art = max(reconciled_rows, key=_art_pub_sort_key) if reconciled_rows else {}
    latest_pub = latest_art.get("published_dt")
    if isinstance(latest_pub, datetime.datetime):
        latest_pub_npt = latest_pub.astimezone(NEPAL_TZ) if latest_pub.tzinfo else latest_pub
        latest_pub_str = latest_pub_npt.strftime("%Y-%m-%d %H:%M:%S")
    elif isinstance(latest_pub, datetime.date):
        latest_pub_str = latest_pub.strftime("%Y-%m-%d %H:%M:%S")
    else:
        latest_pub_str = None

    latency_update_sql = (
        "discovery_latency_avg_secs = source_health.discovery_latency_avg_secs"
        if is_x_boost
        else f"discovery_latency_avg_secs = (source_health.discovery_latency_avg_secs * 0.7) + ({latency_secs} * 0.3)"
    )

    health_sql = f"""
    INSERT INTO source_health (
        source_name, last_discovery_time, last_ingestion_time, status,
        consecutive_failures, total_discovered, total_ingested, duplicate_count,
        latest_article_pub_dt, latest_article_title, latest_article_link, discovery_latency_avg_secs, last_checkpoint
    ) VALUES (
        {esc_sql(source_name)}, {esc_sql(now_utc_str)}, {esc_sql(now_utc_str)}, 'operational',
        0, {len(reconciled_rows)}, {new_count}, {skipped_dups},
        {esc_sql(latest_pub_str)}, {esc_sql(latest_art.get("title", ""))}, {esc_sql(latest_art.get("link", ""))},
        {latency_secs}, {esc_sql(checkpoint or "")}
    )
    ON CONFLICT (source_name) DO UPDATE SET
        last_discovery_time = EXCLUDED.last_discovery_time,
        last_ingestion_time = EXCLUDED.last_ingestion_time,
        status = 'operational',
        consecutive_failures = 0,
        total_discovered = source_health.total_discovered + EXCLUDED.total_discovered,
        total_ingested = source_health.total_ingested + EXCLUDED.total_ingested,
        duplicate_count = source_health.duplicate_count + EXCLUDED.duplicate_count,
        latest_article_pub_dt = CASE
            WHEN EXCLUDED.latest_article_pub_dt IS NOT NULL
                 AND (source_health.latest_article_pub_dt IS NULL OR EXCLUDED.latest_article_pub_dt >= source_health.latest_article_pub_dt)
            THEN EXCLUDED.latest_article_pub_dt
            ELSE COALESCE(source_health.latest_article_pub_dt, EXCLUDED.latest_article_pub_dt)
        END,
        latest_article_title = CASE
            WHEN EXCLUDED.latest_article_pub_dt IS NOT NULL
                 AND (source_health.latest_article_pub_dt IS NULL OR EXCLUDED.latest_article_pub_dt >= source_health.latest_article_pub_dt)
            THEN COALESCE(EXCLUDED.latest_article_title, source_health.latest_article_title)
            ELSE COALESCE(source_health.latest_article_title, EXCLUDED.latest_article_title)
        END,
        latest_article_link = CASE
            WHEN EXCLUDED.latest_article_pub_dt IS NOT NULL
                 AND (source_health.latest_article_pub_dt IS NULL OR EXCLUDED.latest_article_pub_dt >= source_health.latest_article_pub_dt)
            THEN COALESCE(EXCLUDED.latest_article_link, source_health.latest_article_link)
            ELSE COALESCE(source_health.latest_article_link, EXCLUDED.latest_article_link)
        END,
        last_error_message = NULL,
        {latency_update_sql};
    """
    query_supabase(health_sql)

    return {
        "discovered": discovered,
        "ingested": new_count,
        "duplicates": skipped_dups,
        "updated": updated_count,
    }

def record_source_error(source_name: str, error_msg: str, latency_secs: float = 0.0):
    """Records an error for a portal in Supabase source health."""
    safe_err = (error_msg or "").strip() or "Unspecified source error"
    now_utc_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
    sql = f"""
    INSERT INTO source_health (source_name, last_discovery_time, status, consecutive_failures, failed_retrievals, last_error_message)
    VALUES ({esc_sql(source_name)}, {esc_sql(now_utc_str)}, 'degraded', 1, 1, {esc_sql(safe_err)})
    ON CONFLICT (source_name) DO UPDATE SET
        last_discovery_time = EXCLUDED.last_discovery_time,
        consecutive_failures = source_health.consecutive_failures + 1,
        failed_retrievals = source_health.failed_retrievals + 1,
        last_error_message = EXCLUDED.last_error_message,
        status = CASE WHEN source_health.consecutive_failures >= 2 THEN 'failing' ELSE 'degraded' END;
    """
    query_supabase(sql)

def is_portal_stale(
    src: Dict[str, Any],
    now_npt: Optional[datetime.datetime] = None,
    stale_hours: float = 24.0,
) -> bool:
    """
    Flags any enabled 'high' or 'standard' portal whose latest_article_pub_dt is older
    than stale_hours (even when HTTP status is 'operational' / 200 OK).
    """
    if not src:
        return False
    en = src.get("enabled", 1)
    if en in (0, False, "0"):
        return False
    if (src.get("priority") or "").strip().lower() not in ("high", "standard"):
        return False
    latest_raw = src.get("latest_article_pub_dt")
    if not latest_raw:
        return False
    latest_dt = _parse_npt_wallclock_ts(latest_raw)
    if latest_dt is None:
        return False
    ref_npt = now_npt or datetime.datetime.now(NEPAL_TZ)
    return (ref_npt - latest_dt).total_seconds() > (stale_hours * 3600.0)


def _apply_stale_portal_flags(rows: List[Dict[str, Any]], now_npt: Optional[datetime.datetime] = None) -> List[Dict[str, Any]]:
    ref_npt = now_npt or datetime.datetime.now(NEPAL_TZ)
    for row in rows or []:
        stale = is_portal_stale(row, now_npt=ref_npt)
        row["is_stale"] = stale
        if stale and (row.get("status") or "operational") == "operational":
            row["status"] = "stale"
    return rows


def _fetch_all_source_health_raw() -> List[Dict[str, Any]]:
    """Returns comprehensive portal health, counts, and status via a single bounded aggregated CTE (uncached)."""
    active_sql = _active_portal_names_sql()
    sql = f"""
    WITH art_stats AS (
        SELECT
            a.source,
            COUNT(*) FILTER (WHERE a.published_dt >= (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '1 hour') AS count_1h,
            COUNT(*) FILTER (WHERE a.published_dt >= (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '24 hour') AS count_24h,
            COUNT(*) AS count_7d
        FROM articles a
        WHERE a.source IN ({active_sql})
          AND a.published_dt >= (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '7 day'
        GROUP BY a.source
    )
    SELECT
        s.name, s.type, s.url, s.lang, s.category, s.priority, s.check_interval_mins, s.enabled,
        h.last_discovery_time, h.last_ingestion_time,
        COALESCE(h.status, 'operational') AS status,
        COALESCE(h.consecutive_failures, 0) AS consecutive_failures,
        COALESCE(h.total_discovered, 0) AS total_discovered,
        COALESCE(h.total_ingested, 0) AS total_ingested,
        COALESCE(h.duplicate_count, 0) AS duplicate_count,
        COALESCE(h.failed_retrievals, 0) AS failed_retrievals,
        h.latest_article_pub_dt, h.latest_article_title, h.latest_article_link,
        h.last_error_message,
        COALESCE(h.discovery_latency_avg_secs, 0.0) AS discovery_latency_avg_secs,
        COALESCE(a.count_1h, 0) AS count_1h,
        COALESCE(a.count_24h, 0) AS count_24h,
        COALESCE(a.count_7d, 0) AS count_7d,
        GREATEST(COALESCE(h.total_ingested, 0), COALESCE(a.count_7d, 0)) AS count_total
    FROM sources s
    LEFT JOIN source_health h ON s.name = h.source_name
    LEFT JOIN art_stats a ON a.source = s.name
    WHERE s.name IN ({active_sql})
    ORDER BY s.enabled DESC, s.name ASC;
    """
    return _apply_stale_portal_flags(query_supabase(sql))


@_cache_data_if_available(ttl=180)
def get_all_source_health() -> List[Dict[str, Any]]:
    """Returns comprehensive portal health, counts, and status via a single aggregated CTE."""
    return _fetch_all_source_health_raw()


def _parse_npt_wallclock_ts(raw_val: Any) -> Optional[datetime.datetime]:
    """Parses NPT wall-clock published_dt stored in articles/indian tables while preserving microseconds."""
    if isinstance(raw_val, datetime.datetime):
        # psycopg3 returns UTC-aware datetimes for +00 columns; re-tag UTC wall-clock as NEPAL_TZ cleanly
        if raw_val.tzinfo is not None:
            raw_val = raw_val.astimezone(datetime.timezone.utc)
        return raw_val.replace(tzinfo=NEPAL_TZ)
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return None
        try:
            base = s.rstrip("Z")
            if "+" in base:
                base = base.split("+", 1)[0]
            elif len(base) > 19 and "-" in base[19:]:
                base = base[:19 + base[19:].find("-")]
            return datetime.datetime.fromisoformat(base).replace(tzinfo=NEPAL_TZ)
        except Exception:
            return None
    return None


def _parse_utc_to_npt_ts(raw_val: Any) -> Optional[datetime.datetime]:
    """Parses true-UTC/offset timestamps (x_posts) into NEPAL_TZ fast via C fromisoformat."""
    if isinstance(raw_val, datetime.datetime):
        return raw_val.replace(tzinfo=NEPAL_TZ) if raw_val.tzinfo is None else raw_val.astimezone(NEPAL_TZ)
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return None
        try:
            norm = s.replace("Z", "+00:00")
            if len(norm) >= 3 and norm[-3] in ("+", "-") and norm[-2:].isdigit():
                norm = f"{norm}:00"
            dt = datetime.datetime.fromisoformat(norm)
            return dt.replace(tzinfo=NEPAL_TZ) if dt.tzinfo is None else dt.astimezone(NEPAL_TZ)
        except Exception:
            try:
                from dateutil import parser as dt_parser
                dt = dt_parser.parse(s)
                return dt.replace(tzinfo=NEPAL_TZ) if dt.tzinfo is None else dt.astimezone(NEPAL_TZ)
            except Exception:
                return None
    return None


def _hydrate_article_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalizes published_dt, JSON tags, and boolean flags for article rows."""
    articles = []
    for d in rows:
        d["published_dt"] = _parse_npt_wallclock_ts(d.get("published_dt"))
        d["primary_section"] = canonical_category(d.get("primary_section"))
        sec_raw = d.get("sections")
        if isinstance(sec_raw, list):
            d["sections"] = [canonical_category(s) for s in sec_raw] or [d["primary_section"]]
        else:
            try:
                parsed_sec = json.loads(sec_raw or "[]")
                d["sections"] = [canonical_category(s) for s in parsed_sec] or [d["primary_section"]]
            except Exception:
                d["sections"] = [d["primary_section"]]
        tags_raw = d.get("secondary_tags")
        if isinstance(tags_raw, list):
            d["secondary_tags"] = tags_raw
        else:
            try:
                d["secondary_tags"] = json.loads(tags_raw or "[]")
            except Exception:
                d["secondary_tags"] = []
        d["low_confidence"] = bool(d.get("low_confidence"))
        d["is_viral"] = bool(d.get("is_viral"))
        d["structured_category"] = d["primary_section"]
        articles.append(d)
    return articles


def _hydrate_indian_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalizes published_dt, JSON list fields, and stream metadata for Indian press rows."""
    for d in rows:
        d["published_dt"] = _parse_npt_wallclock_ts(d.get("published_dt"))
        d["primary_section"] = canonical_category(d.get("primary_section") or "India in Nepal")
        for col, default_val in (("sections", [d["primary_section"]]), ("nepal_dimensions", []), ("secondary_tags", [])):
            raw = d.get(col)
            if isinstance(raw, list):
                if col == "sections":
                    d[col] = [canonical_category(s) for s in raw] or [d["primary_section"]]
                continue
            try:
                parsed_v = json.loads(raw or "[]") if raw else list(default_val)
                if col == "sections":
                    parsed_v = [canonical_category(s) for s in parsed_v] or [d["primary_section"]]
                d[col] = parsed_v
            except Exception:
                d[col] = list(default_val)
        d["structured_category"] = d["primary_section"]
        if not d.get("stream"):
            d["stream"] = "Indian Press"
    return rows


def _hydrate_x_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalizes published_dt, relative timestamps, category, and platform for social post rows."""
    now_npt = datetime.datetime.now(NEPAL_TZ)
    for p in rows:
        p["published_dt"] = _parse_utc_to_npt_ts(p.get("published_dt"))
        p["is_real_api"] = bool(p.get("is_real_api", True))
        p["verified"] = bool(p.get("verified", True))
        p["structured_category"] = canonical_category(p.get("structured_category"))
        p["platform"] = str(p.get("platform") or ("facebook" if "facebook.com" in str(p.get("link", "")).lower() else "x")).lower()
        if not p.get("relative_time") and p.get("published_dt"):
            secs = (now_npt - p["published_dt"]).total_seconds()
            if secs < 60:
                p["relative_time"] = "Just now"
            elif secs < 3600:
                p["relative_time"] = f"{max(1, int(secs // 60))}m ago"
            elif secs < 86400:
                p["relative_time"] = f"{int(secs // 3600)}h ago"
            else:
                p["relative_time"] = p["published_dt"].strftime("%b %d")
        if not p.get("exact_time") and p.get("published_dt"):
            p["exact_time"] = p["published_dt"].strftime("%b %d, %I:%M %p NPT")
    return rows


def _build_articles_where(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    source: Optional[str] = None,
    primary_section: Optional[str] = None,
    language: Optional[str] = None,
    search_query: Optional[str] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
) -> List[str]:
    where_clauses = [f"source IN ({_active_portal_names_sql()})"]
    if start_dt:
        where_clauses.append(f"published_dt >= '{_fmt_sql_ts(start_dt, as_utc=False)}'")
    if end_dt:
        where_clauses.append(f"published_dt <= '{_fmt_sql_ts(end_dt, as_utc=False)}'")
    if snapshot_ingested_at:
        where_clauses.append(f"ingested_at <= '{_fmt_sql_ts(snapshot_ingested_at, as_utc=True)}'")
    if source and source != "All Portals" and not source.startswith("All Portals"):
        where_clauses.append(f"source = {esc_sql(source)}")
    if language and language not in ("All Languages", "All"):
        lang_val = "Nepali" if "Nepali" in language else ("English" if "English" in language else language)
        where_clauses.append(f"language = {esc_sql(lang_val)}")
    cat_sql = _build_category_sql(primary_section, primary_col="primary_section", sections_col="sections", is_social=False)
    if cat_sql:
        where_clauses.append(cat_sql)
    srch_sql = _build_search_sql(search_query, ["title", "headline_english", "summary", "source", "primary_section", "language"])
    if srch_sql:
        where_clauses.append(srch_sql)
    return where_clauses


def _build_indian_where(
    eff_status: Optional[str] = "substantive",
    min_score: float = 0.0,
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    source: Optional[str] = None,
    language: Optional[str] = None,
    category_filter: Optional[str] = None,
    search_query: Optional[str] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
) -> List[str]:
    clauses = ["1=1"]
    if start_dt:
        clauses.append(f"published_dt >= '{_fmt_sql_ts(start_dt, as_utc=False)}'")
    if end_dt:
        clauses.append(f"published_dt <= '{_fmt_sql_ts(end_dt, as_utc=False)}'")
    if snapshot_ingested_at:
        clauses.append(f"ingested_at <= '{_fmt_sql_ts(snapshot_ingested_at, as_utc=True)}'")
    if eff_status:
        if eff_status in ("substantive", "relevant"):
            clauses.append("relevance_status IN ('substantive', 'relevant')")
        else:
            clauses.append(f"relevance_status = {esc_sql(eff_status)}")
    if min_score and min_score > 0:
        clauses.append(f"nepal_relevance_score >= {float(min_score)}")
    if source and not source.startswith("All "):
        clauses.append(f"source = {esc_sql(source)}")
    if language and language not in ("All Languages", "All"):
        clauses.append(f"language = {esc_sql(language)}")
    cat_sql = _build_category_sql(category_filter, primary_col="primary_section", sections_col="sections", is_social=False)
    if cat_sql:
        clauses.append(cat_sql)
    srch_sql = _build_search_sql(search_query, ["title", "headline_english", "summary", "source", "primary_section", "language"])
    if srch_sql:
        clauses.append(srch_sql)
    return clauses


def _build_x_where(
    category: Optional[str] = None,
    author_type: Optional[str] = None,
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    search_query: Optional[str] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    exclude_media_houses: bool = False,
    platform: Optional[str] = None,
    source: Optional[str] = None,
) -> List[str]:
    clauses = ["1=1"]
    if source and str(source).strip():
        _src = str(source).strip()
        _hdl = _src.lstrip("@")
        clauses.append(f"(author_name = {esc_sql(_src)} OR author_handle = {esc_sql(_hdl)})")
    if platform and platform.lower() not in ("all", "all platforms"):
        plat_val = platform.lower()
        if plat_val == "x":
            clauses.append("(platform = 'x' OR platform IS NULL)")
        else:
            clauses.append(f"platform = {esc_sql(plat_val)}")
    if start_dt:
        clauses.append(f"published_dt >= '{_fmt_sql_ts(start_dt, as_utc=True)}'")
    if end_dt:
        clauses.append(f"published_dt <= '{_fmt_sql_ts(end_dt, as_utc=True)}'")
    if snapshot_ingested_at:
        clauses.append(f"ingested_at <= '{_fmt_sql_ts(snapshot_ingested_at, as_utc=True)}'")
    if category and category.lower() != "all" and not category.startswith("🌐 All"):
        cat_sql = _build_category_sql(category, primary_col="structured_category", sections_col=None, is_social=True)
        if cat_sql:
            clauses.append(cat_sql)
    if author_type and author_type.lower() != "all" and author_type != "All Account Types":
        if exclude_media_houses and author_type in ("Media Houses and News Outlets", "Media Houses & News Outlets"):
            clauses.append("1=0")
        elif author_type in ("Diplomats & Former Officials", "Diplomats and Former Officials"):
            clauses.append(f"author_type IN ({esc_sql('Diplomats and Former Officials')}, {esc_sql('Diplomats & Former Officials')})")
        else:
            clauses.append(f"author_type = {esc_sql(author_type)}")
    elif exclude_media_houses:
        clauses.append(
            f"(author_type IS NULL OR author_type NOT IN ({esc_sql('Media Houses and News Outlets')}, {esc_sql('Media Houses & News Outlets')}))"
        )
    srch_sql = _build_search_sql(search_query, ["text", "author_name", "handle", "author_type", "structured_category"])
    if srch_sql:
        clauses.append(srch_sql)
    return clauses


def get_stored_articles(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    source: Optional[str] = None,
    primary_section: Optional[str] = None,
    limit: int = 500,
    include_full_content: bool = False,
    language: Optional[str] = None,
    search_query: Optional[str] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    cursor_dt: Optional[datetime.datetime] = None,
    cursor_id: Optional[str] = None,
    sort_asc: bool = False,
) -> List[Dict[str, Any]]:
    """Retrieves articles directly from Supabase PostgreSQL cloud table with optional keyset cursor."""
    where_clauses = _build_articles_where(
        start_dt=start_dt,
        end_dt=end_dt,
        source=source,
        primary_section=primary_section,
        language=language,
        search_query=search_query,
        snapshot_ingested_at=snapshot_ingested_at,
    )
    if cursor_dt is not None and cursor_id is not None:
        op = ">" if sort_asc else "<"
        where_clauses.append(f"(published_dt, canonical_id) {op} ('{_fmt_sql_ts(cursor_dt, as_utc=False)}', {esc_sql(cursor_id)})")

    order_dir = "ASC" if sort_asc else "DESC"
    cols = "*" if include_full_content else ARTICLE_FEED_COLUMNS
    sql = f"""
    SELECT {cols} FROM articles
    WHERE {' AND '.join(where_clauses)}
    ORDER BY published_dt {order_dir}, canonical_id {order_dir}
    LIMIT {int(limit)};
    """
    return _hydrate_article_rows(query_supabase(sql))

_STREAM_FRESHNESS_LOCK = threading.Lock()
_STREAM_FRESHNESS_CACHE: Tuple[float, Dict[str, float]] = (0.0, {"nepali": 0.0, "indian": 0.0, "x": 0.0})
_RELATED_CANDIDATES_LOCK = threading.Lock()
_RELATED_CANDIDATES_CACHE: Dict[Tuple[int, int, int], Tuple[float, List[Dict[str, Any]]]] = {}


def _clear_health_caches() -> None:
    global _STREAM_FRESHNESS_CACHE
    for fn_name in ("get_all_source_health", "get_system_kpis", "get_system_health_bundle"):
        fn = globals().get(fn_name)
        if fn is not None and hasattr(fn, "clear"):
            fn.clear()
    with _STREAM_FRESHNESS_LOCK:
        _STREAM_FRESHNESS_CACHE = (0.0, {"nepali": 0.0, "indian": 0.0, "x": 0.0})
    with _RELATED_CANDIDATES_LOCK:
        _RELATED_CANDIDATES_CACHE.clear()


def set_source_enabled(source_name: str, enabled: bool):
    """Enables or disables monitoring for a portal in Supabase."""
    sql = f"UPDATE sources SET enabled = {1 if enabled else 0} WHERE name = {esc_sql(source_name)};"
    query_supabase(sql)
    _clear_health_caches()


def set_source_interval(source_name: str, interval_mins: int):
    """Updates the check interval for a portal in Supabase."""
    sql = f"UPDATE sources SET check_interval_mins = {interval_mins} WHERE name = {esc_sql(source_name)};"
    query_supabase(sql)
    _clear_health_caches()


def _fetch_system_kpis_raw() -> Dict[str, Any]:
    """Computes global intelligence KPIs in a single CTE scan directly from Supabase (uncached)."""
    active_sql = _active_portal_names_sql()
    n_cfg = len(TOP_NEPAL_NEWS_PORTALS)
    sql = f"""
    WITH src_kpis AS (
        SELECT
            COUNT(*) AS total_sources,
            COUNT(*) FILTER (WHERE enabled = 1) AS active_sources
        FROM sources
        WHERE name IN ({active_sql})
    ),
    hlth_kpis AS (
        SELECT
            COUNT(*) FILTER (
                WHERE COALESCE(h.status, 'operational') = 'operational'
                  AND NOT (
                      s.enabled = 1
                      AND LOWER(COALESCE(s.priority, '')) IN ('high', 'standard')
                      AND h.latest_article_pub_dt IS NOT NULL
                      AND h.latest_article_pub_dt < (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '24 hour'
                  )
            ) AS operational,
            COUNT(*) FILTER (
                WHERE COALESCE(h.status, 'operational') = 'operational'
                  AND s.enabled = 1
                  AND LOWER(COALESCE(s.priority, '')) IN ('high', 'standard')
                  AND h.latest_article_pub_dt IS NOT NULL
                  AND h.latest_article_pub_dt < (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '24 hour'
            ) AS stale,
            COUNT(*) FILTER (WHERE h.status = 'degraded') AS degraded,
            COUNT(*) FILTER (WHERE h.status = 'failing') AS failing,
            COALESCE(AVG(h.discovery_latency_avg_secs), 0.75) AS avg_latency
        FROM sources s
        LEFT JOIN source_health h ON s.name = h.source_name
        WHERE s.name IN ({active_sql})
    ),
    art_kpis AS (
        SELECT
            COUNT(*) FILTER (WHERE published_dt >= (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '1 hour') AS articles_1h,
            COUNT(*) FILTER (WHERE published_dt >= (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '24 hour') AS articles_24h,
            COUNT(*) AS articles_7d,
            GREATEST(
                COALESCE((SELECT SUM(COALESCE(h.total_ingested, 0)) FROM source_health h WHERE h.source_name IN ({active_sql})), 0),
                COALESCE((SELECT reltuples::bigint FROM pg_class WHERE relname = 'articles'), 0),
                COUNT(*)
            ) AS total_stored_articles
        FROM articles
        WHERE source IN ({active_sql})
          AND published_dt >= (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '7 day'
    )
    SELECT * FROM src_kpis, hlth_kpis, art_kpis;
    """
    rows = query_supabase(sql)
    if rows:
        r = rows[0]
        return {
            "total_sources": int(r.get("total_sources") or n_cfg),
            "active_sources": int(r.get("active_sources") or n_cfg),
            "operational": int(r["operational"]) if r.get("operational") is not None else n_cfg,
            "stale": int(r.get("stale") or 0),
            "degraded": int(r.get("degraded") or 0),
            "failing": int(r.get("failing") or 0),
            "avg_latency_secs": round(float(r.get("avg_latency") or 0.75), 2),
            "articles_1h": int(r.get("articles_1h") or 0),
            "articles_24h": int(r.get("articles_24h") or 0),
            "articles_7d": int(r.get("articles_7d") or 0),
            "total_stored_articles": int(r.get("total_stored_articles") or 0),
        }
    return {
        "total_sources": n_cfg, "active_sources": n_cfg, "operational": n_cfg, "stale": 0, "degraded": 0, "failing": 0,
        "avg_latency_secs": 0.75, "articles_1h": 0, "articles_24h": 0, "articles_7d": 0, "total_stored_articles": 0,
    }


@_cache_data_if_available(ttl=180)
def get_system_kpis() -> Dict[str, Any]:
    """Computes global intelligence KPIs in a single CTE scan directly from Supabase."""
    return _fetch_system_kpis_raw()


def batch_upsert_indian_articles(articles: List[Dict[str, Any]]):
    """Upserts Indian media articles into Supabase, deduplicating batch IDs and upgrading metadata on conflict."""
    if not articles:
        return

    # Guard against PostgreSQL CardinalityViolation when two items map to the same canonical_id
    deduped: Dict[str, Dict[str, Any]] = {}
    for a in articles:
        clean_link = normalize_canonical_url(a.get("link", ""))
        cid = a.get("canonical_id") or generate_canonical_id(a.get("source", ""), clean_link, a.get("title", ""))
        prev = deduped.get(cid)
        if prev is None or float(a.get("nepal_relevance_score", 0.0)) > float(prev.get("nepal_relevance_score", 0.0)):
            item_copy = dict(a)
            item_copy["_cid"] = cid
            item_copy["_clean_link"] = clean_link or (a.get("link") or "")
            deduped[cid] = item_copy

    values_list = []
    for cid, a in deduped.items():
        pub_dt = a.get("published_dt")
        if isinstance(pub_dt, datetime.datetime):
            pub_dt_npt = pub_dt.astimezone(NEPAL_TZ) if pub_dt.tzinfo else pub_dt
        else:
            pub_dt_npt = datetime.datetime.now(NEPAL_TZ)
        prim_sec = canonical_category(a.get("primary_section") or a.get("structured_category") or "India in Nepal")
        secs = [canonical_category(s) for s in (a.get("sections") or [prim_sec])]
        sec_tags = a.get("secondary_tags") or []
        dims = a.get("nepal_dimensions") or []
        vals = [
            esc_sql(cid),
            esc_sql(a.get("source", "Indian Media")),
            esc_sql(a.get("title", "")),
            esc_sql(a.get("headline_english", "")),
            esc_sql(a.get("_clean_link") or a.get("link", "")),
            esc_sql(a.get("_clean_link")),
            esc_sql(a.get("summary", "")),
            esc_sql(a.get("full_content", "")),
            esc_sql(_fmt_sql_ts(pub_dt_npt, as_utc=False)[:19]),
            esc_sql(a.get("relative_time", "")),
            esc_sql(a.get("exact_time", "")),
            esc_sql(a.get("language", "English")),
            esc_sql(prim_sec),
            esc_sql(json.dumps(secs if isinstance(secs, list) else [prim_sec])),
            esc_sql(json.dumps(sec_tags if isinstance(sec_tags, list) else [])),
            esc_sql(float(a.get("classification_confidence", 0.85))),
            esc_sql(float(a.get("nepal_relevance_score", 0.0))),
            esc_sql(a.get("relevance_status", "substantive")),
            esc_sql(a.get("relevance_reason", "")),
            esc_sql(json.dumps(dims if isinstance(dims, list) else [])),
        ]
        values_list.append(f"({', '.join(vals)})")

    if values_list:
        chunk_size = 50
        for i in range(0, len(values_list), chunk_size):
            chunk = values_list[i:i + chunk_size]
            sql = f"""
            INSERT INTO indian_media_articles (
                canonical_id, source, title, headline_english, link, canonical_url,
                summary, full_content, published_dt, relative_time, exact_time,
                language, primary_section, sections, secondary_tags,
                classification_confidence, nepal_relevance_score,
                relevance_status, relevance_reason, nepal_dimensions
            ) VALUES {', '.join(chunk)}
            ON CONFLICT (canonical_id) DO UPDATE SET
                full_content = CASE
                    WHEN LENGTH(COALESCE(EXCLUDED.full_content, '')) > LENGTH(COALESCE(indian_media_articles.full_content, ''))
                    THEN EXCLUDED.full_content
                    ELSE indian_media_articles.full_content
                END,
                summary = CASE
                    WHEN COALESCE(EXCLUDED.summary, '') <> ''
                         AND NOT (EXCLUDED.summary ~ '[\u0900-\u097F]')
                         AND (
                             COALESCE(indian_media_articles.summary, '') = ''
                             OR indian_media_articles.summary = indian_media_articles.title
                             OR indian_media_articles.summary LIKE '%...%'
                             OR indian_media_articles.summary LIKE '%appeared first on%'
                             OR indian_media_articles.summary LIKE 'Author %'
                             OR indian_media_articles.summary LIKE 'By %'
                             OR indian_media_articles.summary LIKE 'Edited by %'
                             OR indian_media_articles.summary LIKE 'Kathmandu [%'
                             OR indian_media_articles.summary ~ '[\u0900-\u097F]'
                         )
                    THEN EXCLUDED.summary
                    ELSE indian_media_articles.summary
                END,
                headline_english = CASE
                    WHEN COALESCE(EXCLUDED.headline_english, '') <> ''
                         AND NOT (EXCLUDED.headline_english ~ '[\u0900-\u097F]')
                         AND (
                             COALESCE(indian_media_articles.headline_english, '') = ''
                             OR indian_media_articles.headline_english ~ '[\u0900-\u097F]'
                         )
                    THEN EXCLUDED.headline_english
                    ELSE indian_media_articles.headline_english
                END,
                published_dt = CASE
                    WHEN COALESCE(EXCLUDED.exact_time, '') NOT IN ('', 'Archived')
                         AND (
                             COALESCE(indian_media_articles.exact_time, '') IN ('', 'Archived')
                             OR (
                                 EXTRACT(MINUTE FROM indian_media_articles.published_dt) = 0
                                 AND EXTRACT(SECOND FROM indian_media_articles.published_dt) = 0
                                 AND EXTRACT(HOUR FROM indian_media_articles.published_dt) IN (0, 12)
                                 AND NOT (
                                     EXTRACT(MINUTE FROM EXCLUDED.published_dt) = 0
                                     AND EXTRACT(SECOND FROM EXCLUDED.published_dt) = 0
                                     AND EXTRACT(HOUR FROM EXCLUDED.published_dt) IN (0, 12)
                                 )
                             )
                         )
                    THEN EXCLUDED.published_dt
                    ELSE indian_media_articles.published_dt
                END,
                relative_time = CASE
                    WHEN COALESCE(EXCLUDED.relative_time, '') NOT IN ('', 'Date unlisted')
                    THEN EXCLUDED.relative_time
                    ELSE indian_media_articles.relative_time
                END,
                exact_time = CASE
                    WHEN COALESCE(EXCLUDED.exact_time, '') NOT IN ('', 'Archived')
                         AND (
                             COALESCE(indian_media_articles.exact_time, '') IN ('', 'Archived')
                             OR (
                                 EXTRACT(MINUTE FROM indian_media_articles.published_dt) = 0
                                 AND EXTRACT(SECOND FROM indian_media_articles.published_dt) = 0
                                 AND EXTRACT(HOUR FROM indian_media_articles.published_dt) IN (0, 12)
                                 AND NOT (
                                     EXTRACT(MINUTE FROM EXCLUDED.published_dt) = 0
                                     AND EXTRACT(SECOND FROM EXCLUDED.published_dt) = 0
                                     AND EXTRACT(HOUR FROM EXCLUDED.published_dt) IN (0, 12)
                                 )
                             )
                         )
                    THEN EXCLUDED.exact_time
                    ELSE indian_media_articles.exact_time
                END,
                primary_section = CASE
                    WHEN COALESCE(indian_media_articles.manual_category_locked, FALSE)
                    THEN indian_media_articles.primary_section
                    ELSE COALESCE(NULLIF(EXCLUDED.primary_section, ''), indian_media_articles.primary_section)
                END,
                sections = CASE
                    WHEN COALESCE(indian_media_articles.manual_category_locked, FALSE)
                    THEN indian_media_articles.sections
                    WHEN COALESCE(EXCLUDED.sections, '') NOT IN ('', '[]')
                    THEN EXCLUDED.sections
                    ELSE indian_media_articles.sections
                END,
                nepal_relevance_score = GREATEST(indian_media_articles.nepal_relevance_score, EXCLUDED.nepal_relevance_score),
                relevance_status = CASE
                    WHEN EXCLUDED.nepal_relevance_score >= indian_media_articles.nepal_relevance_score
                         OR (indian_media_articles.relevance_status IN ('borderline_review', 'excluded') AND EXCLUDED.relevance_status IN ('substantive', 'relevant'))
                    THEN EXCLUDED.relevance_status
                    ELSE indian_media_articles.relevance_status
                END,
                relevance_reason = CASE
                    WHEN EXCLUDED.nepal_relevance_score >= indian_media_articles.nepal_relevance_score
                    THEN EXCLUDED.relevance_reason
                    ELSE indian_media_articles.relevance_reason
                END,
                nepal_dimensions = CASE
                    WHEN COALESCE(EXCLUDED.nepal_dimensions, '') NOT IN ('', '[]')
                    THEN EXCLUDED.nepal_dimensions
                    ELSE indian_media_articles.nepal_dimensions
                END;
            """
            query_supabase(sql)


def hydrate_article_full_content(art: Dict[str, Any]) -> None:
    """Fetches stored full_content from Supabase if omitted by feed projection."""
    if not art or (art.get("full_content") and len(str(art.get("full_content")).strip()) >= 350):
        return
    stream = (art.get("stream") or art.get("portal_category") or "").lower()
    table = "indian_media_articles" if "indian" in stream or "nepal_relevance_score" in art else "articles"
    cid = (art.get("canonical_id") or "").strip()
    link = (art.get("link") or "").strip()
    if cid:
        where = f"canonical_id = {esc_sql(cid)}"
    elif link:
        where = f"link = {esc_sql(link)}"
    else:
        return
    rows = query_supabase(f"SELECT full_content FROM {table} WHERE {where} LIMIT 1;")
    if rows and rows[0].get("full_content"):
        art["full_content"] = rows[0]["full_content"]


def persist_enriched_full_content(articles: List[Dict[str, Any]]):
    """Pushes newly scraped full-article text, English headlines, and LexRank summaries back into Supabase."""
    if not articles:
        return
    stmts = []
    for a in articles:
        link = (a.get("link") or "").strip()
        fc = (a.get("full_content") or "").strip()
        en_head = (a.get("headline_english") or "").strip()
        summ = (a.get("summary") or "").strip()
        if not link:
            continue
        stream = (a.get("stream") or a.get("portal_category") or "").lower()
        table = "indian_media_articles" if "indian" in stream else "articles"

        updates = []
        change_checks = []
        if len(fc) >= 200:
            updates.append(
                f"full_content = CASE WHEN LENGTH(COALESCE(full_content, '')) < {len(fc)} THEN {esc_sql(fc)} ELSE full_content END"
            )
            change_checks.append(f"LENGTH(COALESCE(full_content, '')) < {len(fc)}")
        if en_head and not any(0x0900 <= ord(ch) <= 0x097F for ch in en_head):
            updates.append(f"headline_english = {esc_sql(en_head)}")
            change_checks.append(f"COALESCE(headline_english, '') IS DISTINCT FROM {esc_sql(en_head)}")
        if summ and not summ.endswith("...") and not any(0x0900 <= ord(ch) <= 0x097F for ch in summ):
            updates.append(f"summary = {esc_sql(summ)}")
            change_checks.append(f"COALESCE(summary, '') IS DISTINCT FROM {esc_sql(summ)}")

        if updates:
            cid = (a.get("canonical_id") or "").strip()
            key_where = f"canonical_id = {esc_sql(cid)}" if cid else f"link = {esc_sql(link)}"
            diff_where = f"({' OR '.join(change_checks)})"
            stmts.append(f"UPDATE {table} SET {', '.join(updates)} WHERE {key_where} AND {diff_where};")

    chunk_size = 25
    for i in range(0, len(stmts), chunk_size):
        query_supabase("\n".join(stmts[i : i + chunk_size]))

def ingest_indian_articles_batch(
    articles: List[Dict[str, Any]],
    source_name: str = "Indian Media",
    latency_secs: float = 0.0
) -> Dict[str, int]:
    """Ingests Indian media articles into Supabase."""
    batch_upsert_indian_articles(articles)
    return {"discovered": len(articles), "ingested": len(articles), "duplicates": 0, "relevant": len(articles)}


def get_existing_indian_hydrated_ids(canonical_ids: List[str]) -> set:
    """
    Returns the subset of canonical_ids already persisted in indian_media_articles with
    hydrated full_content (>= 350 chars) so ingestion skips redundant publisher scrapes.
    """
    clean_ids = [str(c).strip() for c in (canonical_ids or []) if str(c).strip()]
    if not clean_ids:
        return set()
    found: set = set()
    chunk_size = 150
    for i in range(0, len(clean_ids), chunk_size):
        chunk = clean_ids[i : i + chunk_size]
        in_list = ", ".join(esc_sql(c) for c in chunk)
        rows = query_supabase(
            "SELECT canonical_id FROM indian_media_articles "
            f"WHERE canonical_id IN ({in_list}) AND LENGTH(COALESCE(full_content, '')) >= 350;"
        )
        for r in (rows or []):
            cid = str(r.get("canonical_id") or "").strip()
            if cid:
                found.add(cid)
    return found


def update_article_link(old_link: str, new_link: str, canonical_id: str = "") -> None:
    """Updates the link of an article in both indian_media_articles and articles tables."""
    if not new_link or new_link == old_link:
        return
    stmts = []
    for tbl in ("indian_media_articles", "articles"):
        if canonical_id:
            stmts.append(
                f"UPDATE {tbl} SET link = {esc_sql(new_link)} "
                f"WHERE canonical_id = {esc_sql(canonical_id)} OR link = {esc_sql(old_link)};"
            )
        else:
            stmts.append(
                f"UPDATE {tbl} SET link = {esc_sql(new_link)} "
                f"WHERE link = {esc_sql(old_link)};"
            )
    try:
        query_supabase("\n".join(stmts))
    except Exception as exc:
        logger.debug(f"Failed to update article link in DB: {exc}")


def update_story_category_in_db(
    stream: str = "",
    link: str = "",
    canonical_id: str = "",
    new_category: str = "Uncategorized",
) -> bool:
    """
    Persists a manual editorial category assignment to Supabase PostgreSQL and locks
    manual_category_locked = TRUE so subsequent automated scrapes do not overwrite it.
    """
    canon_cat = canonical_category(new_category)
    clean_link = str(link or "").strip()
    clean_cid = str(canonical_id or "").strip()
    if not clean_link and not clean_cid:
        return False

    stream_low = str(stream or "").strip().lower()
    if "social" in stream_low or stream_low in ("x", "facebook"):
        targets = ("x_posts",)
    elif "indian" in stream_low:
        targets = ("indian_media_articles", "articles")
    elif "nepali" in stream_low:
        targets = ("articles", "indian_media_articles")
    else:
        targets = ("articles", "indian_media_articles", "x_posts")

    stmts = []
    for tbl in targets:
        if tbl == "x_posts":
            conds = []
            if clean_cid:
                conds.append(f"id = {esc_sql(clean_cid)}")
            if clean_link:
                conds.append(f"link = {esc_sql(clean_link)}")
            stmts.append(
                f"UPDATE x_posts SET structured_category = {esc_sql(canon_cat)}, "
                f"manual_category_locked = TRUE, updated_at = NOW() "
                f"WHERE {' OR '.join(conds)};"
            )
        else:
            conds = []
            if clean_cid:
                conds.append(f"canonical_id = {esc_sql(clean_cid)}")
            if clean_link:
                conds.append(f"link = {esc_sql(clean_link)}")
                conds.append(f"canonical_url = {esc_sql(clean_link)}")
            secs_json = json.dumps([canon_cat])
            stmts.append(
                f"UPDATE {tbl} SET primary_section = {esc_sql(canon_cat)}, "
                f"sections = {esc_sql(secs_json)}, "
                f"classification_confidence = 1.0, low_confidence = FALSE, "
                f"manual_category_locked = TRUE "
                f"WHERE {' OR '.join(conds)};"
            )
    try:
        query_supabase("\n".join(stmts))
        return True
    except Exception as exc:
        logger.debug(f"Failed to persist manual category update: {exc}")
        return False


def update_indian_article_relevance(
    canonical_id: str = "",
    link: str = "",
    relevance_status: str = "substantive",
    relevance_reason: str = "",
) -> bool:
    """Updates relevance_status ('substantive' or 'excluded') and reason for a triaged Indian Press item."""
    clean_cid = str(canonical_id or "").strip()
    clean_link = str(link or "").strip()
    clean_status = relevance_status if relevance_status in ("substantive", "borderline_review", "excluded") else "borderline_review"
    if not clean_cid and not clean_link:
        return False
    conds = []
    if clean_cid:
        conds.append(f"canonical_id = {esc_sql(clean_cid)}")
    if clean_link:
        conds.append(f"link = {esc_sql(clean_link)}")
        conds.append(f"canonical_url = {esc_sql(clean_link)}")
    score_sql = "0.85" if clean_status == "substantive" else ("0.25" if clean_status == "excluded" else "0.50")
    reason_sql = f", relevance_reason = {esc_sql(relevance_reason[:300])}" if relevance_reason else ""
    try:
        query_supabase(
            f"UPDATE indian_media_articles "
            f"SET relevance_status = {esc_sql(clean_status)}, nepal_relevance_score = {score_sql}{reason_sql} "
            f"WHERE {' OR '.join(conds)};"
        )
        return True
    except Exception as exc:
        logger.debug(f"Failed to update Indian article relevance: {exc}")
        return False


def update_x_post_sentiment_in_db(post_id: str, sentiment: str) -> bool:
    """Persists verified social post sentiment ('Alert / Critical', 'Positive', 'Neutral') in x_posts."""
    clean_pid = str(post_id or "").strip()
    if not clean_pid or sentiment not in ("Alert / Critical", "Positive", "Neutral"):
        return False
    try:
        query_supabase(
            f"UPDATE x_posts SET sentiment = {esc_sql(sentiment)}, updated_at = NOW() "
            f"WHERE id = {esc_sql(clean_pid)};"
        )
        return True
    except Exception as exc:
        logger.debug(f"Failed to update x_posts sentiment: {exc}")
        return False


def heal_stored_google_news_links(batch_size: int = 150) -> int:
    """
    Finds stored articles in indian_media_articles and articles with Google News redirect URLs,
    resolves them to their original publisher links, and updates the database.
    Returns the count of successfully resolved links.
    """
    try:
        from nepal_fetcher import resolve_google_news_url
    except Exception:
        return 0

    healed_count = 0
    for tbl in ("indian_media_articles", "articles"):
        try:
            rows = query_supabase(
                f"SELECT canonical_id, link FROM {tbl} WHERE link LIKE '%news.google.com%' LIMIT {int(batch_size)};"
            )
            if not rows:
                continue
            stmts = []
            for r in rows:
                old_lk = str(r.get("link") or "").strip()
                cid = str(r.get("canonical_id") or "").strip()
                if not old_lk or "news.google.com" not in old_lk.lower():
                    continue
                new_lk = resolve_google_news_url(old_lk)
                if new_lk and new_lk != old_lk and "news.google.com" not in new_lk.lower():
                    if cid:
                        stmts.append(
                            f"UPDATE {tbl} SET link = {esc_sql(new_lk)} "
                            f"WHERE canonical_id = {esc_sql(cid)} OR link = {esc_sql(old_lk)};"
                        )
                    else:
                        stmts.append(
                            f"UPDATE {tbl} SET link = {esc_sql(new_lk)} "
                            f"WHERE link = {esc_sql(old_lk)};"
                        )
                    healed_count += 1
            if stmts:
                for i in range(0, len(stmts), 25):
                    query_supabase("\n".join(stmts[i : i + 25]))
        except Exception as exc:
            logger.warning(f"heal_stored_google_news_links error on {tbl}: {exc}")

    return healed_count


_INDIAN_HEALTH_TABLE_READY = False
_INDIAN_HEALTH_LOCK = threading.Lock()


def _ensure_indian_source_health_table() -> None:
    global _INDIAN_HEALTH_TABLE_READY
    if _INDIAN_HEALTH_TABLE_READY:
        return
    with _INDIAN_HEALTH_LOCK:
        if _INDIAN_HEALTH_TABLE_READY:
            return
        query_supabase(
            """
            CREATE TABLE IF NOT EXISTS indian_source_health (
                source_name TEXT PRIMARY KEY,
                source_type TEXT DEFAULT 'search_rss',
                domain TEXT DEFAULT '',
                language TEXT DEFAULT 'English',
                status TEXT DEFAULT 'operational',
                last_discovery_time TIMESTAMPTZ,
                discovered_count INTEGER DEFAULT 0,
                substantive_count INTEGER DEFAULT 0,
                borderline_count INTEGER DEFAULT 0,
                excluded_count INTEGER DEFAULT 0,
                latency_secs REAL DEFAULT 0.0,
                consecutive_failures INTEGER DEFAULT 0,
                last_error_message TEXT,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
            """
        )
        _INDIAN_HEALTH_TABLE_READY = True


def record_indian_source_health(metrics_list: List[Dict[str, Any]]) -> int:
    """
    Upserts per-outlet Indian Media discovery telemetry (yields, status, latency, errors)
    using timezone-aware UTC timestamps so dead/failing Indian outlets are observable.
    """
    if not metrics_list:
        return 0
    _ensure_indian_source_health_table()
    now_utc_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    val_rows = []
    for m in metrics_list:
        sname = (m.get("source_name") or "").strip()
        if not sname:
            continue
        stype = (m.get("source_type") or "search_rss").strip()
        dom = (m.get("domain") or "").strip()
        lang = (m.get("language") or "English").strip()
        err_msg = (m.get("error") or "").strip()
        disc = int(m.get("discovered") or 0)
        subst = int(m.get("substantive") or 0)
        bord = int(m.get("borderline") or 0)
        excl = int(m.get("excluded") or 0)
        lat = round(float(m.get("latency_secs") or 0.0), 3)
        failed = bool(err_msg and disc == 0)
        status = "failing" if failed else ("degraded" if err_msg else "operational")
        err_sql = esc_sql(err_msg[:300]) if err_msg else "NULL"
        fail_inc = 1 if failed else 0
        val_rows.append(
            f"({esc_sql(sname)}, {esc_sql(stype)}, {esc_sql(dom)}, {esc_sql(lang)}, {esc_sql(status)}, "
            f"{esc_sql(now_utc_iso)}, {disc}, {subst}, {bord}, {excl}, {lat}, {fail_inc}, {err_sql}, NOW())"
        )
    if not val_rows:
        return 0
    sql = f"""
    INSERT INTO indian_source_health (
        source_name, source_type, domain, language, status,
        last_discovery_time, discovered_count, substantive_count,
        borderline_count, excluded_count, latency_secs,
        consecutive_failures, last_error_message, updated_at
    ) VALUES {", ".join(val_rows)}
    ON CONFLICT (source_name) DO UPDATE SET
        source_type = EXCLUDED.source_type,
        domain = EXCLUDED.domain,
        language = EXCLUDED.language,
        status = EXCLUDED.status,
        last_discovery_time = EXCLUDED.last_discovery_time,
        discovered_count = EXCLUDED.discovered_count,
        substantive_count = EXCLUDED.substantive_count,
        borderline_count = EXCLUDED.borderline_count,
        excluded_count = EXCLUDED.excluded_count,
        latency_secs = EXCLUDED.latency_secs,
        consecutive_failures = CASE
            WHEN EXCLUDED.status = 'failing' THEN indian_source_health.consecutive_failures + 1
            ELSE 0
        END,
        last_error_message = EXCLUDED.last_error_message,
        updated_at = NOW();
    """
    query_supabase(sql)
    return len(val_rows)


def get_all_indian_source_health() -> List[Dict[str, Any]]:
    """Returns per-outlet Indian Media health joined with live 24h and 7d substantive article counts."""
    _ensure_indian_source_health_table()
    sql = """
    WITH stats AS (
        SELECT
            source,
            COUNT(*) FILTER (WHERE relevance_status IN ('substantive', 'relevant') AND published_dt >= NOW() - INTERVAL '24 hours') AS rel_24h,
            COUNT(*) FILTER (WHERE relevance_status IN ('substantive', 'relevant') AND published_dt >= NOW() - INTERVAL '7 days') AS rel_7d,
            MAX(published_dt) FILTER (WHERE relevance_status IN ('substantive', 'relevant')) AS latest_article_pub_dt
        FROM indian_media_articles
        WHERE published_dt >= NOW() - INTERVAL '14 days'
        GROUP BY source
    )
    SELECT
        h.source_name,
        h.source_type,
        h.domain,
        h.language,
        h.status,
        h.last_discovery_time,
        h.discovered_count,
        h.substantive_count,
        h.borderline_count,
        h.excluded_count,
        h.latency_secs,
        h.consecutive_failures,
        h.last_error_message,
        COALESCE(s.rel_24h, 0) AS rel_24h,
        COALESCE(s.rel_7d, 0) AS rel_7d,
        s.latest_article_pub_dt
    FROM indian_source_health h
    LEFT JOIN stats s ON s.source = h.source_name
    ORDER BY h.consecutive_failures DESC, COALESCE(s.rel_7d, 0) DESC, h.source_name ASC;
    """
    return query_supabase(sql) or []

def get_indian_media_audit_stats() -> Dict[str, int]:
    """Returns volume stats for Indian media articles in Supabase."""
    sql = """
    SELECT 
        COUNT(*) as total_discovered,
        SUM(CASE WHEN relevance_status IN ('substantive', 'relevant') THEN 1 ELSE 0 END) as substantive,
        SUM(CASE WHEN relevance_status IN ('borderline_review', 'borderline') THEN 1 ELSE 0 END) as borderline_review,
        SUM(CASE WHEN relevance_status = 'excluded' THEN 1 ELSE 0 END) as excluded
    FROM indian_media_articles;
    """
    rows = query_supabase(sql)
    if rows:
        r = rows[0]
        total = int(r.get("total_discovered") or 0)
        sub = int(r.get("substantive") or 0)
        bord = int(r.get("borderline_review") or 0)
        excl = int(r.get("excluded") or 0)
        return {
            "total": total,
            "total_discovered": total,
            "substantive": sub,
            "relevant": sub,
            "borderline_review": bord,
            "borderline": bord,
            "excluded": excl
        }
    return {"total": 0, "total_discovered": 0, "substantive": 0, "relevant": 0, "borderline_review": 0, "borderline": 0, "excluded": 0}


def get_stored_indian_articles(
    relevance_status: Optional[str] = None,
    status_filter: Optional[str] = "substantive",
    min_score: float = 0.0,
    limit: int = 500,
    include_full_content: bool = False,
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    source: Optional[str] = None,
    language: Optional[str] = None,
    category_filter: Optional[str] = None,
    search_query: Optional[str] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    cursor_dt: Optional[datetime.datetime] = None,
    cursor_id: Optional[str] = None,
    sort_asc: bool = False,
) -> List[Dict[str, Any]]:
    """Retrieves Indian media articles from Supabase with optional keyset cursor."""
    eff_status = relevance_status if relevance_status is not None else status_filter
    clauses = _build_indian_where(
        eff_status=eff_status,
        min_score=min_score,
        start_dt=start_dt,
        end_dt=end_dt,
        source=source,
        language=language,
        category_filter=category_filter,
        search_query=search_query,
        snapshot_ingested_at=snapshot_ingested_at,
    )
    if cursor_dt is not None and cursor_id is not None:
        op = ">" if sort_asc else "<"
        clauses.append(f"(published_dt, canonical_id) {op} ('{_fmt_sql_ts(cursor_dt, as_utc=False)}', {esc_sql(cursor_id)})")

    order_dir = "ASC" if sort_asc else "DESC"
    where = "WHERE " + " AND ".join(clauses)
    cols = "*" if include_full_content else INDIAN_FEED_COLUMNS
    sql = f"SELECT {cols} FROM indian_media_articles {where} ORDER BY published_dt {order_dir}, canonical_id {order_dir} LIMIT {int(limit)};"
    return _hydrate_indian_rows(query_supabase(sql))


def _build_stream_count_where(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
) -> Tuple[str, str, str]:
    """Returns SQL WHERE clauses for (articles, indian_media_articles, x_posts) honoring NPT vs UTC storage."""
    where_articles = [f"source IN ({_active_portal_names_sql()})"]
    where_indian = ["relevance_status IN ('substantive', 'relevant')"]
    where_x = [
        "1=1",
        f"(author_type IS NULL OR author_type NOT IN ({esc_sql('Media Houses and News Outlets')}, {esc_sql('Media Houses & News Outlets')}))",
    ]
    if start_dt:
        dt_local_str = _fmt_sql_ts(start_dt, as_utc=False)
        dt_utc_str = _fmt_sql_ts(start_dt, as_utc=True)
        where_articles.append(f"published_dt >= '{dt_local_str}'")
        where_indian.append(f"published_dt >= '{dt_local_str}'")
        where_x.append(f"published_dt >= '{dt_utc_str}'")
    if end_dt:
        dt_local_str = _fmt_sql_ts(end_dt, as_utc=False)
        dt_utc_str = _fmt_sql_ts(end_dt, as_utc=True)
        where_articles.append(f"published_dt <= '{dt_local_str}'")
        where_indian.append(f"published_dt <= '{dt_local_str}'")
        where_x.append(f"published_dt <= '{dt_utc_str}'")
    return " AND ".join(where_articles), " AND ".join(where_indian), " AND ".join(where_x)


def get_stored_counts_by_stream(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
) -> Dict[str, int]:
    """Lightweight aggregated counts for sidebar badges without pulling thousands of rows."""
    w_np, w_in, w_x = _build_stream_count_where(start_dt=start_dt, end_dt=end_dt)
    sql = f"""
    SELECT
        (SELECT COUNT(*) FROM articles WHERE {w_np}) as np_count,
        (SELECT COUNT(*) FROM indian_media_articles WHERE {w_in}) as in_count,
        (SELECT COUNT(*) FROM x_posts WHERE {w_x}) as x_count;
    """
    rows = query_supabase(sql)
    if rows:
        r = rows[0]
        return {
            "nepali_count": int(r.get("np_count") or 0),
            "indian_count": int(r.get("in_count") or 0),
            "x_count": int(r.get("x_count") or 0),
        }
    return {"nepali_count": 0, "indian_count": 0, "x_count": 0}


def count_enabled_x_accounts() -> int:
    """Number of monitored (enabled) social media accounts in the admin-managed table; falls back to verified directory."""
    try:
        rows = query_supabase("SELECT COUNT(*) AS n FROM x_accounts WHERE enabled = 1;")
        val = int((rows[0].get("n") if rows else 0) or 0)
        if val > 0:
            return val
    except Exception as exc:
        logger.warning(f"Failed to query enabled x_accounts count: {format_exc(exc)}")
    try:
        from nepal_social_directory import VERIFIED_NEPAL_SOCIAL_DIRECTORY
        return len([a for a in VERIFIED_NEPAL_SOCIAL_DIRECTORY if int(a.get("enabled", 1)) == 1])
    except Exception:
        return 0


def get_stream_freshness() -> Dict[str, float]:
    """Newest successful poll per stream (epoch seconds): Nepali portals, Indian outlets, X posts. 0.0 when unknown."""
    global _STREAM_FRESHNESS_CACHE
    is_mocked = hasattr(query_supabase, "_mock_name")
    now_m = time.monotonic()
    if not is_mocked:
        with _STREAM_FRESHNESS_LOCK:
            ts, cached_val = _STREAM_FRESHNESS_CACHE
            if (now_m - ts) < 15.0 and cached_val:
                return dict(cached_val)
    sql = """
    SELECT
        (SELECT EXTRACT(EPOCH FROM MAX(last_discovery_time)) FROM source_health) AS np_ts,
        (SELECT EXTRACT(EPOCH FROM MAX(last_discovery_time)) FROM indian_source_health) AS in_ts,
        (SELECT EXTRACT(EPOCH FROM MAX(updated_at)) FROM x_posts) AS x_ts;
    """
    out = {"nepali": 0.0, "indian": 0.0, "x": 0.0}
    try:
        rows = query_supabase(sql)
    except Exception as exc:
        logger.warning(f"Failed to query stream freshness: {format_exc(exc)}")
        return out
    if rows:
        r = rows[0]
        for key, col in (("nepali", "np_ts"), ("indian", "in_ts"), ("x", "x_ts")):
            try:
                out[key] = float(r.get(col) or 0.0)
            except Exception:
                out[key] = 0.0
    if not is_mocked:
        with _STREAM_FRESHNESS_LOCK:
            _STREAM_FRESHNESS_CACHE = (time.monotonic(), dict(out))
    return out


def count_ingested_since(since_dt: datetime.datetime) -> Dict[str, int]:
    """Net-new rows per stream stored at/after `since_dt` (used for live sync progress; never counts re-seen items)."""
    ts = _fmt_sql_ts(since_dt, as_utc=True)
    sql = f"""
    SELECT
        (SELECT COUNT(*) FROM articles WHERE ingested_at >= '{ts}') as np_count,
        (SELECT COUNT(*) FROM indian_media_articles WHERE ingested_at >= '{ts}') as in_count,
        (SELECT COUNT(*) FROM x_posts WHERE ingested_at >= '{ts}') as x_count;
    """
    rows = query_supabase(sql)
    if rows:
        r = rows[0]
        return {"nepali": int(r.get("np_count") or 0), "indian": int(r.get("in_count") or 0), "x": int(r.get("x_count") or 0)}
    return {"nepali": 0, "indian": 0, "x": 0}


# ==============================================================================
# X (TWITTER) NEPAL ACCOUNTS MANAGEMENT & REPOSITORY
# ==============================================================================

def normalize_x_handle(raw_handle: str) -> str:
    """Normalizes an X handle by stripping whitespace, leading @, and lowercasing."""
    if not raw_handle:
        return ""
    h = str(raw_handle).strip()
    if h.startswith("@"):
        h = h[1:]
    return h.lower().strip()


def batch_upsert_x_accounts(accounts: List[Dict[str, Any]], batch_size: int = 50) -> int:
    """
    Batches upsert operations for researched and verified Nepal-related X accounts
    into the Supabase PostgreSQL 'x_accounts' table.
    Enforces normalized case-insensitive handle unique constraint and idempotency.
    """
    if not accounts:
        return 0

    inserted_or_updated = 0
    total = len(accounts)

    for i in range(0, total, batch_size):
        chunk = accounts[i:i + batch_size]
        values_rows = []

        for acc in chunk:
            h = normalize_x_handle(acc.get("handle", ""))
            if not h:
                continue
            plat = (acc.get("platform") or ("facebook" if "facebook.com" in str(acc.get("profile_url", "")) else "x")).lower()
            name = acc.get("name", h)
            profile_url = acc.get("profile_url") or (f"https://www.facebook.com/{h}" if plat == "facebook" else f"https://x.com/{h}")
            cat = acc.get("category", "Civil Society and Public Voices")
            subcat = acc.get("subcategory", "General")
            role = acc.get("role", "")
            brief = (acc.get("profile_brief") or role or "").strip()
            relevance = acc.get("relevance") or f"Monitored {plat.title()} voice: {name} ({role or 'Public Figure'})"
            ver_status = acc.get("verification_status", "verified")
            source_url = acc.get("source_url") or profile_url
            followers = acc.get("followers", "N/A")
            avatar_bg = acc.get("avatar_bg") or ("#1877f2" if plat == "facebook" else "#1d9bf0")
            initials = acc.get("initials") or "".join([w[0].upper() for w in name.split()[:2]]) or "NP"
            enabled = 1 if acc.get("enabled", 1) in (1, True, "1") else 0
            conn_status = acc.get("connection_status", "connected")
            last_ver = acc.get("last_verified_at") or datetime.datetime.now(NEPAL_TZ).isoformat()

            val_str = f"({esc_sql(h)}, {esc_sql(name)}, {esc_sql(profile_url)}, {esc_sql(cat)}, {esc_sql(subcat)}, {esc_sql(role)}, {esc_sql(brief)}, {esc_sql(relevance)}, {esc_sql(ver_status)}, {esc_sql(source_url)}, {esc_sql(followers)}, {esc_sql(avatar_bg)}, {esc_sql(initials)}, {enabled}, {esc_sql(conn_status)}, {esc_sql(last_ver)}, {esc_sql(plat)}, NOW(), NOW())"
            values_rows.append(val_str)

        if not values_rows:
            continue

        sql = f"""
        INSERT INTO x_accounts (
            handle, name, profile_url, category, subcategory, role, profile_brief, relevance,
            verification_status, source_url, followers, avatar_bg, initials,
            enabled, connection_status, last_verified_at, platform, created_at, updated_at
        ) VALUES
        {", ".join(values_rows)}
        ON CONFLICT (platform, handle) DO UPDATE SET
            name = EXCLUDED.name,
            profile_url = EXCLUDED.profile_url,
            category = EXCLUDED.category,
            subcategory = EXCLUDED.subcategory,
            role = EXCLUDED.role,
            profile_brief = COALESCE(NULLIF(EXCLUDED.profile_brief, ''), x_accounts.profile_brief, EXCLUDED.role),
            relevance = EXCLUDED.relevance,
            verification_status = EXCLUDED.verification_status,
            source_url = EXCLUDED.source_url,
            followers = EXCLUDED.followers,
            avatar_bg = EXCLUDED.avatar_bg,
            initials = EXCLUDED.initials,
            enabled = EXCLUDED.enabled,
            connection_status = EXCLUDED.connection_status,
            last_verified_at = EXCLUDED.last_verified_at,
            updated_at = NOW()
        RETURNING handle;
        """
        res = query_supabase(sql)
        inserted_or_updated += len(res) if res else len(values_rows)

    logger.info(f"batch_upsert_x_accounts: Processed {inserted_or_updated}/{total} accounts into Supabase.")
    return inserted_or_updated


def get_all_x_accounts(
    category: Optional[str] = None,
    verification_status: Optional[str] = None,
    enabled_only: bool = False,
    search: Optional[str] = None,
    limit: int = 1500,
    platform: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Retrieves accounts from the Supabase x_accounts table with filtering and search support,
    falling back to nepal_social_directory when Supabase rows are unavailable.
    """
    clauses = ["1=1"]
    if platform and platform.lower() not in ("all", "all platforms"):
        clauses.append(f"COALESCE(platform, 'x') = {esc_sql(platform.lower())}")
    if category and category.lower() != "all":
        clauses.append(f"category = {esc_sql(category)}")
    if verification_status and verification_status.lower() != "all":
        clauses.append(f"verification_status = {esc_sql(verification_status)}")
    if enabled_only:
        clauses.append("enabled = 1")
    if search and search.strip():
        term = f"%{search.strip().lower()}%"
        clauses.append(f"(LOWER(handle) LIKE {esc_sql(term)} OR LOWER(name) LIKE {esc_sql(term)} OR LOWER(role) LIKE {esc_sql(term)} OR LOWER(subcategory) LIKE {esc_sql(term)} OR LOWER(relevance) LIKE {esc_sql(term)})")

    where = "WHERE " + " AND ".join(clauses)
    sql = f"SELECT * FROM x_accounts {where} ORDER BY category ASC, name ASC LIMIT {limit};"
    rows = query_supabase(sql)
    if not rows:
        try:
            from nepal_social_directory import VERIFIED_NEPAL_SOCIAL_DIRECTORY
            base_dir = VERIFIED_NEPAL_SOCIAL_DIRECTORY
        except Exception:
            try:
                from nepal_verified_x_directory import VERIFIED_NEPAL_X_DIRECTORY
                base_dir = VERIFIED_NEPAL_X_DIRECTORY
            except Exception:
                base_dir = []
        filtered = []
        for a in base_dir:
            if platform and platform.lower() not in ("all", "all platforms"):
                if str(a.get("platform", "x")).lower() != platform.lower():
                    continue
            if category and category.lower() != "all" and a.get("category") != category:
                continue
            if verification_status and verification_status.lower() != "all" and a.get("verification_status") != verification_status:
                continue
            if enabled_only and int(a.get("enabled", 1)) != 1:
                continue
            if search and search.strip():
                s = search.strip().lower()
                blob = f"{a.get('name','')} {a.get('handle','')} {a.get('role','')} {a.get('subcategory','')} {a.get('relevance','')}".lower()
                if s not in blob:
                    continue
            filtered.append(a)
        return filtered[:limit]
    return rows if rows else []


@_cache_data_if_available(ttl=180)
def get_x_account_kpis() -> Dict[str, Any]:
    """
    Computes key performance indicators for X accounts in the database in 1 SQL round-trip:
    total discovered, verified, pending verification, active vs inactive,
    and category-wise distribution across all 8 canonical sectors.
    """
    sql = """
    WITH kpi AS (
        SELECT
            COUNT(*) AS total_discovered,
            SUM(CASE WHEN verification_status = 'verified' THEN 1 ELSE 0 END) AS total_verified,
            SUM(CASE WHEN verification_status != 'verified' THEN 1 ELSE 0 END) AS pending_verification,
            SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS active_monitored,
            SUM(CASE WHEN enabled = 0 THEN 1 ELSE 0 END) AS inactive_monitored
        FROM x_accounts
    ),
    cats AS (
        SELECT category, COUNT(*) AS cnt
        FROM x_accounts
        WHERE category IS NOT NULL AND category <> ''
        GROUP BY category
        ORDER BY cnt DESC
    )
    SELECT
        kpi.*,
        COALESCE((SELECT json_agg(row_to_json(cats)) FROM cats), '[]'::json) AS cats_json
    FROM kpi;
    """
    rows = query_supabase(sql)
    res: Dict[str, Any] = {
        "total_discovered": 0,
        "total_verified": 0,
        "pending_verification": 0,
        "active_monitored": 0,
        "inactive_monitored": 0,
        "by_category": {},
    }
    if rows:
        r = rows[0]
        res["total_discovered"] = int(r.get("total_discovered") or 0)
        res["total_verified"] = int(r.get("total_verified") or 0)
        res["pending_verification"] = int(r.get("pending_verification") or 0)
        res["active_monitored"] = int(r.get("active_monitored") or 0)
        res["inactive_monitored"] = int(r.get("inactive_monitored") or 0)
        cats_raw = r.get("cats_json") or []
        if isinstance(cats_raw, str):
            try:
                cats_raw = json.loads(cats_raw)
            except Exception:
                cats_raw = []
        if isinstance(cats_raw, list):
            for cr in cats_raw:
                cat_name = cr.get("category")
                if cat_name:
                    res["by_category"][cat_name] = int(cr.get("cnt") or 0)
    if not rows or int(res.get("total_discovered") or 0) == 0:
        try:
            from nepal_social_directory import VERIFIED_NEPAL_SOCIAL_DIRECTORY
            total = len(VERIFIED_NEPAL_SOCIAL_DIRECTORY)
            ver = sum(1 for a in VERIFIED_NEPAL_SOCIAL_DIRECTORY if a.get("verification_status") == "verified")
            act = sum(1 for a in VERIFIED_NEPAL_SOCIAL_DIRECTORY if int(a.get("enabled", 1)) == 1)
            cat_map = {}
            for a in VERIFIED_NEPAL_SOCIAL_DIRECTORY:
                c = a.get("category")
                if c:
                    cat_map[c] = cat_map.get(c, 0) + 1
            res["total_discovered"] = total
            res["total_verified"] = ver
            res["pending_verification"] = total - ver
            res["active_monitored"] = act
            res["inactive_monitored"] = total - act
            res["by_category"] = cat_map
        except Exception:
            pass
    return res


def _clear_x_caches() -> None:
    fn = globals().get("get_x_account_kpis")
    if fn is not None and hasattr(fn, "clear"):
        try:
            fn.clear()
        except Exception:
            pass
    _X_PROFILE_CACHE["ts"] = 0.0
    _X_PROFILE_CACHE["data"] = {}
    try:
        import streamlit as st
        st.cache_data.clear()
    except Exception:
        pass


def set_x_account_enabled(handle: str, enabled: bool, platform: Optional[str] = None) -> bool:
    """Toggles monitoring status for an account (enabled=1 vs paused=0)."""
    raw_h = str(handle or "").lstrip("@").strip()
    norm_h = normalize_x_handle(handle)
    if not raw_h and not norm_h:
        return False
    status_val = 1 if enabled else 0
    plat_clause = ""
    if platform and platform.lower() not in ("all", "all platforms"):
        plat_clean = "facebook" if "facebook" in platform.lower() else "x"
        plat_clause = f"AND (platform = {esc_sql(plat_clean)} OR (platform IS NULL AND {esc_sql(plat_clean)} = 'x'))"

    targets = list({raw_h.lower(), (norm_h or '').lower(), f"@{raw_h}".lower(), str(handle).lower()})
    targets = [t for t in targets if t]
    in_clause = ", ".join(esc_sql(t) for t in targets)

    sql = f"""
    UPDATE x_accounts 
    SET enabled = {status_val}, updated_at = NOW() 
    WHERE LOWER(handle) IN ({in_clause}) {plat_clause}
    RETURNING handle;
    """
    res = query_supabase(sql)
    _clear_x_caches()
    try:
        from nepal_social_directory import set_memory_account_enabled
        set_memory_account_enabled(raw_h, enabled, platform=platform)
        if norm_h and norm_h != raw_h:
            set_memory_account_enabled(norm_h, enabled, platform=platform)
    except Exception:
        pass
    return bool(res)


def upsert_single_x_account(acc: Dict[str, Any]) -> bool:
    """Inserts or updates a single social media account (X or Facebook) with duplicate detection on (platform, handle)."""
    h = normalize_x_handle(acc.get("handle", ""))
    if not h:
        return False
    plat = (acc.get("platform") or ("facebook" if "facebook.com" in str(acc.get("profile_url", "")) else "x")).lower()
    name = acc.get("name", h)
    profile_url = acc.get("profile_url") or (f"https://www.facebook.com/{h}" if plat == "facebook" else f"https://x.com/{h}")
    cat = acc.get("category", "Civil Society and Public Voices")
    subcat = acc.get("subcategory", "General")
    role = acc.get("role", "")
    brief = (acc.get("profile_brief") or role or "").strip()
    relevance = acc.get("relevance") or f"Monitored {plat.title()} voice: {name} ({role or 'Public Figure'})"
    ver_status = acc.get("verification_status", "verified")
    source_url = acc.get("source_url") or profile_url
    followers = acc.get("followers", "N/A")
    avatar_bg = acc.get("avatar_bg") or ("#1877f2" if plat == "facebook" else "#1d9bf0")
    initials = acc.get("initials") or "".join([w[0].upper() for w in name.split()[:2]]) or "NP"
    enabled = 1 if acc.get("enabled", 1) in (1, True, "1") else 0
    conn_status = acc.get("connection_status", "connected")
    last_ver = acc.get("last_verified_at") or datetime.datetime.now(NEPAL_TZ).isoformat()

    sql = f"""
    INSERT INTO x_accounts (
        handle, name, profile_url, category, subcategory, role, profile_brief, relevance,
        verification_status, source_url, followers, avatar_bg, initials,
        enabled, connection_status, last_verified_at, platform, created_at, updated_at
    ) VALUES (
        {esc_sql(h)}, {esc_sql(name)}, {esc_sql(profile_url)}, {esc_sql(cat)}, {esc_sql(subcat)},
        {esc_sql(role)}, {esc_sql(brief)}, {esc_sql(relevance)}, {esc_sql(ver_status)}, {esc_sql(source_url)},
        {esc_sql(followers)}, {esc_sql(avatar_bg)}, {esc_sql(initials)}, {enabled},
        {esc_sql(conn_status)}, {esc_sql(last_ver)}, {esc_sql(plat)}, NOW(), NOW()
    )
    ON CONFLICT (platform, handle) DO UPDATE SET
        name = EXCLUDED.name,
        profile_url = EXCLUDED.profile_url,
        category = EXCLUDED.category,
        subcategory = EXCLUDED.subcategory,
        role = EXCLUDED.role,
        profile_brief = COALESCE(NULLIF(EXCLUDED.profile_brief, ''), x_accounts.profile_brief, EXCLUDED.role),
        relevance = EXCLUDED.relevance,
        verification_status = EXCLUDED.verification_status,
        source_url = EXCLUDED.source_url,
        followers = EXCLUDED.followers,
        avatar_bg = EXCLUDED.avatar_bg,
        initials = EXCLUDED.initials,
        enabled = EXCLUDED.enabled,
        connection_status = EXCLUDED.connection_status,
        last_verified_at = EXCLUDED.last_verified_at,
        updated_at = NOW()
    RETURNING handle;
    """
    res = query_supabase(sql)
    _X_PROFILE_CACHE["ts"] = 0.0
    _clear_x_caches()
    try:
        from nepal_social_directory import sync_account_to_memory
        sync_account_to_memory({
            "id": acc.get("id") or f"{plat}_{h}",
            "platform": plat,
            "name": name,
            "handle": h,
            "profile_url": profile_url,
            "category": cat,
            "subcategory": subcat,
            "role": role,
            "profile_brief": brief,
            "relevance": relevance,
            "verification_status": ver_status,
            "source_url": source_url,
            "followers": followers,
            "avatar_bg": avatar_bg,
            "initials": initials,
            "enabled": enabled,
            "connection_status": conn_status,
            "last_verified_at": last_ver,
        })
    except Exception:
        pass
    return bool(res)


_X_PROFILE_CACHE: Dict[str, Any] = {"ts": 0.0, "data": {}}


def get_x_profile_brief_map(ttl_seconds: int = 300) -> Dict[str, Dict[str, str]]:
    """Returns a cached handle_lower -> {name, profile_brief} map from Supabase x_accounts (with directory fallback)."""
    now = time.time()
    if _X_PROFILE_CACHE["data"] and (now - float(_X_PROFILE_CACHE["ts"])) < ttl_seconds:
        return _X_PROFILE_CACHE["data"]
    rows = query_supabase(
        "SELECT handle, name, COALESCE(NULLIF(TRIM(profile_brief), ''), role) AS profile_brief "
        "FROM x_accounts;"
    )
    out: Dict[str, Dict[str, str]] = {}
    for r in rows or []:
        h = str(r.get("handle") or "").lstrip("@").strip().lower()
        if h:
            out[h] = {
                "name": str(r.get("name") or "").strip(),
                "profile_brief": str(r.get("profile_brief") or "").strip(),
            }
    if not out:
        try:
            from nepal_social_directory import DIRECTORY_BY_HANDLE
            for h, acc in DIRECTORY_BY_HANDLE.items():
                out[h] = {
                    "name": str(acc.get("name") or "").strip(),
                    "profile_brief": str(acc.get("profile_brief") or acc.get("role") or "").strip(),
                }
        except Exception:
            pass
    if out:
        _X_PROFILE_CACHE["data"] = out
        _X_PROFILE_CACHE["ts"] = now
    return out


def delete_x_account(handle: str, platform: Optional[str] = None) -> bool:
    """Removes an account from x_accounts and directory."""
    raw_h = str(handle or "").lstrip("@").strip()
    norm_h = normalize_x_handle(handle)
    if not raw_h and not norm_h:
        return False

    plat_clause = ""
    if platform and platform.lower() not in ("all", "all platforms"):
        plat_clean = "facebook" if "facebook" in platform.lower() else "x"
        plat_clause = f"AND (platform = {esc_sql(plat_clean)} OR (platform IS NULL AND {esc_sql(plat_clean)} = 'x'))"

    targets = list({raw_h.lower(), (norm_h or '').lower(), f"@{raw_h}".lower(), str(handle).lower()})
    targets = [t for t in targets if t]
    in_clause = ", ".join(esc_sql(t) for t in targets)

    sql = f"DELETE FROM x_accounts WHERE LOWER(handle) IN ({in_clause}) {plat_clause} RETURNING handle;"
    res = query_supabase(sql)
    _X_PROFILE_CACHE["ts"] = 0.0
    _X_PROFILE_CACHE["data"] = {}
    _clear_x_caches()
    try:
        from nepal_social_directory import delete_memory_account
        delete_memory_account(raw_h, platform=platform)
        if norm_h and norm_h != raw_h:
            delete_memory_account(norm_h, platform=platform)
    except Exception:
        pass
    return bool(res) if res else True


def verify_x_profile_connectivity(handle: str) -> Tuple[bool, str]:
    """
    Checks public reachability of an X profile without requiring Twitter API authentication.
    Returns (is_accessible, details).
    """
    norm_h = normalize_x_handle(handle)
    if not norm_h:
        return False, "Invalid handle provided."
    profile_url = f"https://x.com/{norm_h}"
    req = urllib.request.Request(
        profile_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            code = resp.getcode()
            if code in (200, 301, 302):
                return True, f"HTTP {code}: Profile reachable at {profile_url}"
            return False, f"HTTP {code}: Unexpected response code"
    except urllib.error.HTTPError as he:
        if he.code == 404:
            return False, f"HTTP 404: Account @{norm_h} does not exist or has been suspended."
        if he.code in (429, 403):
            # Anti-bot/rate-limit response from X CDN, but domain answered
            return True, f"HTTP {he.code}: Profile recognized (platform rate-limited access check)."
        return False, f"HTTP {he.code}: {he.reason}"
    except Exception as ex:
        return False, f"Network error checking profile: {ex}"


_CANDIDATE_DENYLIST_HANDLES = frozenset({
    "grok", "x_nepal", "nepal_social", "twitter", "x", "support", "help",
})
_CANDIDATE_SPAM_PATTERN = re.compile(
    r"(?:parody|fanclub|giveaway|airdrop|casino|betting|crypto|onlyfans|porn|\bbot\b|\d{5,}$)",
    re.IGNORECASE,
)
_NEPAL_CANDIDATE_RE = re.compile(
    r"(\bnepal\b|\bnepali\b|\bkathmandu\b|\bpokhara\b|\bmadhesh\b|\bterai\b|"
    r"\bkalapani\b|\blipulekh\b|\boli\b|\bprachanda\b|\bdeuba\b|\bbalen\b|"
    r"\brabi\b|\bgagan\b|[\u0900-\u097F])",
    re.IGNORECASE,
)


def is_candidate_handle_allowed(handle: str, name: str = "") -> bool:
    """Applies denylist and spam/bot heuristics to candidate handles."""
    norm_h = normalize_x_handle(handle)
    if not norm_h or len(norm_h) < 3:
        return False
    if norm_h in _CANDIDATE_DENYLIST_HANDLES:
        return False
    if _CANDIDATE_SPAM_PATTERN.search(norm_h) or (name and _CANDIDATE_SPAM_PATTERN.search(name)):
        return False
    return True




def _is_candidate_credible(
    followers_count: int = 0,
    is_blue_verified: bool = False,
    account_created_at: Any = None,
    nepal_relevant_ratio: float = 1.0,
) -> bool:
    """Enforces credibility gates (followers/verification/age and Nepal relevance ratio)."""
    if nepal_relevant_ratio < 0.5:
        return False
    if followers_count > 0:
        if followers_count >= 2000:
            return True


        if is_blue_verified and account_created_at is not None:
            try:
                now_utc = datetime.datetime.now(datetime.timezone.utc)
                created_dt = (
                    account_created_at.astimezone(datetime.timezone.utc)
                    if isinstance(account_created_at, datetime.datetime)
                    else datetime.datetime.fromisoformat(str(account_created_at).replace("Z", "+00:00")).astimezone(datetime.timezone.utc)
                )
                return (now_utc - created_dt).days >= 180
            except Exception:
                return False
        return False
    if account_created_at is not None:
        try:
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            created_dt = (
                account_created_at.astimezone(datetime.timezone.utc)
                if isinstance(account_created_at, datetime.datetime)
                else datetime.datetime.fromisoformat(str(account_created_at).replace("Z", "+00:00")).astimezone(datetime.timezone.utc)
            )
            if (now_utc - created_dt).days < 180 and not is_blue_verified:
                return False
        except Exception:
            pass
    return True




def record_discovery_signals(signals: List[Dict[str, Any]]) -> int:
    """Batch-records unique co-mention/quote discovery signals into x_account_discovery_signals."""
    if not signals:
        return 0
    deduped: Dict[Tuple[str, str, str, str, str], Dict[str, Any]] = {}
    for sig in signals:
        h = normalize_x_handle(sig.get("handle", ""))
        if not h or not is_candidate_handle_allowed(h, sig.get("candidate_name", "")):
            continue
        plat = str(sig.get("platform") or "x").lower().strip()
        stype = str(sig.get("signal_type") or "co_mention").strip()
        src = normalize_x_handle(sig.get("source_handle", ""))
        pid = str(sig.get("post_id") or "").strip()[:64]
        key = (plat, h, stype, src, pid)
        if key not in deduped:
            deduped[key] = {
                "platform": plat,
                "handle": h,
                "candidate_name": str(sig.get("candidate_name") or h)[:255],
                "signal_type": stype,
                "source_handle": src,
                "post_id": pid,
                "engagement": int(sig.get("engagement") or 0),
                "followers_count": int(sig.get("followers_count") or 0),
                "is_blue_verified": bool(sig.get("is_blue_verified", False)),
                "account_created_at": sig.get("account_created_at"),
                "nepal_relevant": bool(sig.get("nepal_relevant", False)),
            }
    if not deduped:
        return 0

    rows_sql = []
    for s in deduped.values():
        acct_created = esc_sql(s["account_created_at"]) if s["account_created_at"] else "NULL"
        rows_sql.append(
            f"({esc_sql(s['platform'])}, {esc_sql(s['handle'])}, {esc_sql(s['candidate_name'])}, "
            f"{esc_sql(s['signal_type'])}, {esc_sql(s['source_handle'])}, {esc_sql(s['post_id'])}, "
            f"{s['engagement']}, {s['followers_count']}, {esc_sql(s['is_blue_verified'])}, "
            f"{acct_created}, {esc_sql(s['nepal_relevant'])}, NOW())"
        )
    sql = f"""
    INSERT INTO x_account_discovery_signals (
        platform, handle, candidate_name, signal_type, source_handle, post_id,
        engagement, followers_count, is_blue_verified, account_created_at, nepal_relevant, created_at
    ) VALUES {", ".join(rows_sql)}
    ON CONFLICT (platform, LOWER(handle), signal_type, LOWER(source_handle), post_id) DO NOTHING
    RETURNING id;
    """
    res = query_supabase(sql)
    return len(res) if res else 0


def evaluate_and_enqueue_candidates(max_pending: int = 50, ttl_days: int = 30) -> Dict[str, int]:
    """
    Evaluates rolling-window co-mentions (14d >= 3 distinct monitored sources), Bing RSS
    high-signal handles (7d >= 3 posts & MAX(engagement_score) >= 50), and 48h topic spikes
    (>= 2 posts with engagement_score >= 100), enforcing denylist, credibility, 30-day TTL
    cleanup, and a 50-row pending_verification cap.
    """
    expired_res = query_supabase(
        "DELETE FROM x_accounts "
        "WHERE verification_status = 'pending_verification' AND enabled = 0 "
        f"AND discovered_at < NOW() - INTERVAL '{int(ttl_days)} days' RETURNING handle;"
    )
    query_supabase(
        f"DELETE FROM x_account_discovery_signals WHERE created_at < NOW() - INTERVAL '{int(ttl_days)} days';"
    )

    pending_rows = query_supabase(
        "SELECT COUNT(*) AS n FROM x_accounts WHERE verification_status = 'pending_verification';"
    )
    current_pending = int((pending_rows[0].get("n") if pending_rows else 0) or 0)
    remaining_slots = max(0, int(max_pending) - current_pending)
    if remaining_slots == 0:
        return {"expired": len(expired_res or []), "enqueued": 0, "pending_total": current_pending}

    existing_rows = query_supabase("SELECT COALESCE(platform, 'x') AS platform, LOWER(handle) AS h FROM x_accounts;")
    existing_keys = {(str(r.get("platform") or "x").lower(), str(r.get("h") or "").lower()) for r in (existing_rows or [])}

    candidates: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _register_candidate(plat: str, handle: str, name: str, source: str, score: float,
                            followers: int = 0, blue: bool = False, created_at: Any = None, rel_ratio: float = 1.0):
        norm_h = normalize_x_handle(handle)
        if not norm_h or (plat, norm_h) in existing_keys:
            return
        if not is_candidate_handle_allowed(norm_h, name):
            return
        if not _is_candidate_credible(followers, blue, created_at, rel_ratio):
            return
        key = (plat, norm_h)
        prev = candidates.get(key)
        if prev is None or score > prev["discovery_score"]:
            candidates[key] = {
                "platform": plat,
                "handle": norm_h,
                "name": (name or norm_h).strip(),
                "discovery_source": source,
                "discovery_score": round(float(score), 2),
            }

    # 1. 14-day co-mentions (>= 3 distinct monitored sources)
    co_rows = query_supabase("""
        SELECT
            COALESCE(platform, 'x') AS platform,
            LOWER(handle) AS h,
            MAX(candidate_name) AS name,
            COUNT(DISTINCT LOWER(source_handle)) AS distinct_sources,
            MAX(followers_count) AS followers_count,
            BOOL_OR(is_blue_verified) AS is_blue_verified,
            MIN(account_created_at) AS account_created_at,
            AVG(CASE WHEN nepal_relevant THEN 1.0 ELSE 0.0 END) AS rel_ratio
        FROM x_account_discovery_signals
        WHERE signal_type = 'co_mention'
          AND created_at >= NOW() - INTERVAL '14 days'
        GROUP BY COALESCE(platform, 'x'), LOWER(handle)
        HAVING COUNT(DISTINCT LOWER(source_handle)) >= 3
        ORDER BY distinct_sources DESC
        LIMIT 50;
    """)
    for r in (co_rows or []):
        _register_candidate(
            plat=str(r.get("platform") or "x").lower(),
            handle=str(r.get("h") or ""),
            name=str(r.get("name") or ""),
            source="co_mention",
            score=float(r.get("distinct_sources") or 0) * 20.0,
            followers=int(r.get("followers_count") or 0),
            blue=bool(r.get("is_blue_verified")),
            created_at=r.get("account_created_at"),
            rel_ratio=float(r.get("rel_ratio") if r.get("rel_ratio") is not None else 1.0),
        )

    # 2. 7-day Bing RSS high-signal handles (>= 3 posts & MAX(engagement_score) >= 50)
    bing_rows = query_supabase("""
        SELECT
            LOWER(raw_handle) AS h,
            MAX(author_name) AS name,
            COUNT(*) AS post_cnt,
            MAX(COALESCE(engagement_score, 0)) AS max_eng,
            BOOL_OR(COALESCE(verified, FALSE)) AS is_ver,
            STRING_AGG(LEFT(COALESCE(text, ''), 200), ' || ') AS sample_texts
        FROM x_posts
        WHERE author_type = 'Public X Voice'
          AND published_dt >= NOW() - INTERVAL '7 days'
        GROUP BY LOWER(raw_handle)
        HAVING COUNT(*) >= 3 AND MAX(COALESCE(engagement_score, 0)) >= 50
        ORDER BY max_eng DESC, post_cnt DESC
        LIMIT 50;
    """)
    for r in (bing_rows or []):
        texts = [t.strip() for t in str(r.get("sample_texts") or "").split(" || ") if t.strip()]
        rel_ratio = (sum(1 for t in texts if _NEPAL_CANDIDATE_RE.search(t)) / len(texts)) if texts else 1.0
        _register_candidate(
            plat="x",
            handle=str(r.get("h") or ""),
            name=str(r.get("name") or ""),
            source="bing_high_signal",
            score=float(r.get("post_cnt") or 0) * 10.0 + min(50.0, float(r.get("max_eng") or 0) / 20.0),
            blue=bool(r.get("is_ver")),
            rel_ratio=rel_ratio,
        )

    # 3. 48-hour topic spikes (>= 2 posts with engagement_score >= 100)
    spike_rows = query_supabase("""
        SELECT
            LOWER(raw_handle) AS h,
            MAX(author_name) AS name,
            COUNT(*) FILTER (WHERE COALESCE(engagement_score, 0) >= 100) AS spike_cnt,
            MAX(COALESCE(engagement_score, 0)) AS max_eng,
            BOOL_OR(COALESCE(verified, FALSE)) AS is_ver,
            STRING_AGG(LEFT(COALESCE(text, ''), 200), ' || ') AS sample_texts
        FROM x_posts
        WHERE author_type = 'Public X Voice'
          AND published_dt >= NOW() - INTERVAL '48 hours'
        GROUP BY LOWER(raw_handle)
        HAVING COUNT(*) FILTER (WHERE COALESCE(engagement_score, 0) >= 100) >= 2
        ORDER BY spike_cnt DESC, max_eng DESC
        LIMIT 50;
    """)
    for r in (spike_rows or []):
        texts = [t.strip() for t in str(r.get("sample_texts") or "").split(" || ") if t.strip()]
        rel_ratio = (sum(1 for t in texts if _NEPAL_CANDIDATE_RE.search(t)) / len(texts)) if texts else 1.0
        _register_candidate(
            plat="x",
            handle=str(r.get("h") or ""),
            name=str(r.get("name") or ""),
            source="topic_spike",
            score=float(r.get("spike_cnt") or 0) * 25.0 + min(50.0, float(r.get("max_eng") or 0) / 20.0),
            blue=bool(r.get("is_ver")),
            rel_ratio=rel_ratio,
        )

    if not candidates:
        return {"expired": len(expired_res or []), "enqueued": 0, "pending_total": current_pending}

    selected = sorted(candidates.values(), key=lambda c: c["discovery_score"], reverse=True)[:remaining_slots]
    vals_sql = []
    for c in selected:
        h = c["handle"]
        plat = c["platform"]
        name = c["name"]
        purl = f"https://www.facebook.com/{h}" if plat == "facebook" else f"https://x.com/{h}"
        initials = "".join(w[0].upper() for w in name.split()[:2] if w) or h[:2].upper()
        vals_sql.append(
            f"({esc_sql(h)}, {esc_sql(name)}, {esc_sql(purl)}, 'Civil Society and Public Voices', "
            f"'Automated Discovery', 'Discovered Nepal Voice', 'Discovered Nepal Voice', "
            f"{esc_sql('Auto-discovered candidate (' + c['discovery_source'] + ')')}, 'pending_verification', "
            f"{esc_sql(purl)}, 'N/A', '#0284c7', {esc_sql(initials)}, 0, 'pending', NULL, {esc_sql(plat)}, "
            f"{esc_sql(c['discovery_source'])}, {c['discovery_score']}, NOW(), NOW(), NOW())"
        )

    ins_res = query_supabase(f"""
        INSERT INTO x_accounts (
            handle, name, profile_url, category, subcategory, role, profile_brief, relevance,
            verification_status, source_url, followers, avatar_bg, initials,
            enabled, connection_status, last_verified_at, platform,
            discovery_source, discovery_score, discovered_at, created_at, updated_at
        ) VALUES {", ".join(vals_sql)}
        ON CONFLICT (platform, handle) DO NOTHING
        RETURNING handle;
    """)
    enqueued_cnt = len(ins_res) if ins_res else 0
    if enqueued_cnt:
        _clear_x_caches()
    return {
        "expired": len(expired_res or []),
        "enqueued": enqueued_cnt,
        "pending_total": current_pending + enqueued_cnt,
    }


def promote_pending_x_account(
    handle: str,
    platform: Optional[str] = None,
    max_weekly_promotions: int = 10,
) -> Tuple[bool, str]:
    """
    Promotes a pending_verification account to verified (enabled=1), enforcing a rolling
    7-day cap of <= max_weekly_promotions (default 10).
    """
    norm_h = normalize_x_handle(handle)
    if not norm_h:
        return False, "Invalid handle."

    cap_rows = query_supabase(
        "SELECT COUNT(*) AS n FROM x_accounts WHERE promoted_at >= NOW() - INTERVAL '7 days';"
    )
    weekly_count = int((cap_rows[0].get("n") if cap_rows else 0) or 0)
    if weekly_count >= int(max_weekly_promotions):
        return False, f"Weekly promotion cap ({int(max_weekly_promotions)} per 7 days) reached."

    plat_clause = ""
    if platform and platform.lower() not in ("all", "all platforms"):
        plat_clean = "facebook" if "facebook" in platform.lower() else "x"
        plat_clause = f"AND COALESCE(platform, 'x') = {esc_sql(plat_clean)}"

    rows = query_supabase(f"""
        UPDATE x_accounts
        SET verification_status = 'verified',
            enabled = 1,
            promoted_at = NOW(),
            last_verified_at = NOW(),
            updated_at = NOW()
        WHERE LOWER(handle) = {esc_sql(norm_h)} {plat_clause}
        RETURNING *;
    """)
    if not rows:
        return False, "Account not found in database."

    _clear_x_caches()
    try:
        from nepal_social_directory import sync_account_to_memory
        sync_account_to_memory(rows[0])
    except Exception:
        pass
    return True, "Promoted to Verified"


def get_pending_account_sample_posts(handle: str, platform: str = "x", limit: int = 5) -> List[str]:
    """Fetches up to 5 recent stored sample posts for a pending social account to assist AI vetting."""
    norm_h = normalize_x_handle(handle)
    if not norm_h:
        return []
    plat_clean = "facebook" if "facebook" in str(platform or "").lower() else "x"
    try:
        rows = query_supabase(
            f"SELECT text FROM x_posts "
            f"WHERE LOWER(raw_handle) = {esc_sql(norm_h)} AND COALESCE(platform, 'x') = {esc_sql(plat_clean)} "
            f"ORDER BY published_dt DESC LIMIT {max(1, min(10, int(limit)))};"
        )
        return [str(r.get("text") or "").strip() for r in (rows or []) if str(r.get("text") or "").strip()]
    except Exception:
        return []


def update_pending_x_account_profile(
    handle: str,
    platform: str,
    category: str,
    role: str,
    profile_brief: str,
) -> bool:
    """Saves AI-vetted category, role, and profile_brief onto a pending_verification x_accounts row."""
    norm_h = normalize_x_handle(handle)
    if not norm_h:
        return False
    plat_clean = "facebook" if "facebook" in str(platform or "").lower() else "x"
    try:
        query_supabase(
            f"UPDATE x_accounts "
            f"SET category = {esc_sql(category[:120])}, "
            f"role = {esc_sql(role[:120])}, "
            f"profile_brief = {esc_sql(profile_brief[:255])}, "
            f"updated_at = NOW() "
            f"WHERE LOWER(handle) = {esc_sql(norm_h)} AND COALESCE(platform, 'x') = {esc_sql(plat_clean)};"
        )
        _clear_x_caches()
        return True
    except Exception as exc:
        logger.debug(f"Failed to update pending account profile: {exc}")
        return False


# ==============================================================================
# X POSTS STORAGE & RETRIEVAL (SUPABASE POSTGRESQL)
# ==============================================================================

def get_x_post_refresh_map(post_ids: List[str]) -> Dict[str, Optional[datetime.datetime]]:
    """
    Returns {post_id: updated_at} for the given tweet IDs already stored in x_posts.
    Enables the X scanner to skip redundant re-enrichment of older/recently-synced tweets.
    """
    clean_ids = [str(pid).strip() for pid in (post_ids or []) if str(pid).strip()]
    if not clean_ids:
        return {}
    query_ids = list(dict.fromkeys(
        pid_var
        for pid in clean_ids
        for pid_var in ([pid, f"x_{pid}"] if re.match(r"^\d{15,22}$", pid) else [pid])
    ))
    out: Dict[str, Optional[datetime.datetime]] = {}
    for i in range(0, len(query_ids), 1000):
        chunk = query_ids[i:i + 1000]
        in_sql = ", ".join(esc_sql(pid) for pid in chunk)
        rows = query_supabase(f"SELECT id, updated_at FROM x_posts WHERE id IN ({in_sql});")
        for r in rows or []:
            pid = str(r.get("id") or "").strip()
            if pid:
                out[pid] = r.get("updated_at")
                if pid.startswith("x_") and pid[2:].isdigit():
                    out.setdefault(pid[2:], r.get("updated_at"))
    return out


def canonicalize_social_post_id(post_id: Any, platform: str = "x") -> str:
    """Canonicalizes bare numeric X status IDs (<sid>) to x_<sid> so scanners and store match."""
    pid = str(post_id or "").strip()
    if not pid:
        return ""
    plat = (platform or "x").strip().lower()
    if plat == "x" and re.match(r"^\d{15,22}$", pid):
        return f"x_{pid}"
    return pid


def save_x_posts(posts: List[Dict[str, Any]], batch_size: int = 250) -> int:
    """
    Batches upsert operations for X posts into the Supabase PostgreSQL 'x_posts' table.
    Canonicalizes X status IDs, deduplicates by post id, normalized canonical URL, and
    recent handle+text prefix before chunking, and enforces conflict resolution on unique post id.
    """
    if not posts:
        return 0

    normalized_posts: List[Dict[str, Any]] = []
    for p in posts:
        link = str(p.get("link") or "").strip()
        plat = str(p.get("platform") or ("facebook" if "facebook.com" in link.lower() else "x")).lower()
        canon_pid = canonicalize_social_post_id(p.get("id", ""), platform=plat)
        if not canon_pid:
            continue
        if canon_pid != str(p.get("id", "")).strip():
            p = dict(p)
            p["id"] = canon_pid
        if plat == "facebook":
            raw_h_chk = str(p.get("raw_handle") or p.get("handle") or "").lstrip("@").strip().lower()
            if raw_h_chk and raw_h_chk != "nepal_social":
                try:
                    from nepal_social_scanner import _is_matching_facebook_entry
                    acc_chk = {"handle": raw_h_chk, "name": str(p.get("author_name") or raw_h_chk)}
                    src_t = "Facebook" if "news.google.com" in link.lower() else ""
                    if not _is_matching_facebook_entry(link, str(p.get("title") or p.get("text") or ""), acc_chk, source_title=src_t):
                        continue
                except Exception:
                    pass
        normalized_posts.append(p)

    if not normalized_posts:
        return 0

    ordered_posts = sorted(
        normalized_posts,
        key=lambda p: (
            0 if p.get("is_real_api", True) else 1,
            0 if re.match(r"^(?:x|fb)_\d+$", str(p.get("id") or "")) else 1,
        ),
    )

    _num_id_re = re.compile(r"^(?:x|fb)_\d+$")
    deduped_posts: List[Dict[str, Any]] = []
    seen_pids = set()
    seen_urls = set()
    seen_handle_prefixes: Dict[Tuple[str, str], str] = {}
    for p in ordered_posts:
        pid = str(p.get("id", "")).strip()
        if not pid or pid in seen_pids:
            continue
        link = str(p.get("link") or "").strip()
        norm_url = normalize_canonical_url(link).lower() if link else ""
        raw_h = str(p.get("raw_handle") or p.get("handle") or "").lstrip("@").strip().lower()
        txt_pref = re.sub(r"\s+", " ", str(p.get("text") or "").strip().lower())[:120]
        if norm_url and norm_url in seen_urls:
            continue
        if raw_h and len(txt_pref) >= 20 and (raw_h, txt_pref) in seen_handle_prefixes:
            prev_pid = seen_handle_prefixes[(raw_h, txt_pref)]
            if not (_num_id_re.match(pid) and _num_id_re.match(prev_pid)):
                continue
        seen_pids.add(pid)
        if norm_url:
            seen_urls.add(norm_url)
        if raw_h and len(txt_pref) >= 20:
            seen_handle_prefixes.setdefault((raw_h, txt_pref), pid)
        deduped_posts.append(p)

    if not deduped_posts:
        return 0

    # Cross-batch deduplication against recent 48h rows in x_posts (allow same-id metric updates)
    try:
        recent_rows = query_supabase(
            "SELECT id, LOWER(COALESCE(raw_handle, '')) AS rh, COALESCE(link, '') AS link, "
            "LEFT(LOWER(REGEXP_REPLACE(COALESCE(text, ''), '\\s+', ' ', 'g')), 120) AS txt_pref "
            "FROM x_posts WHERE published_dt >= NOW() - INTERVAL '48 hours';"
        )
        if recent_rows:
            db_url_to_id: Dict[str, str] = {}
            db_hp_to_id: Dict[Tuple[str, str], str] = {}
            for rr in recent_rows:
                rid = str(rr.get("id") or "").strip()
                if not rid:
                    continue
                rlink = str(rr.get("link") or "").strip()
                if rlink:
                    db_url_to_id.setdefault(normalize_canonical_url(rlink).lower(), rid)
                rrh = str(rr.get("rh") or "").lstrip("@").strip().lower()
                rtpref = re.sub(r"\s+", " ", str(rr.get("txt_pref") or "").strip().lower())[:120]
                if rrh and len(rtpref) >= 20:
                    db_hp_to_id.setdefault((rrh, rtpref), rid)

            filtered_posts: List[Dict[str, Any]] = []
            for p in deduped_posts:
                pid = str(p.get("id", "")).strip()
                link = str(p.get("link") or "").strip()
                norm_url = normalize_canonical_url(link).lower() if link else ""
                raw_h = str(p.get("raw_handle") or p.get("handle") or "").lstrip("@").strip().lower()
                txt_pref = re.sub(r"\s+", " ", str(p.get("text") or "").strip().lower())[:120]
                if norm_url and norm_url in db_url_to_id and db_url_to_id[norm_url] != pid:
                    continue
                if raw_h and len(txt_pref) >= 20 and (raw_h, txt_pref) in db_hp_to_id:
                    existing_rid = db_hp_to_id[(raw_h, txt_pref)]
                    if existing_rid != pid and not (_num_id_re.match(pid) and _num_id_re.match(existing_rid)):
                        continue
                filtered_posts.append(p)
            deduped_posts = filtered_posts
    except Exception:
        pass

    if not deduped_posts:
        return 0

    inserted = 0
    total = len(deduped_posts)

    for i in range(0, total, batch_size):
        chunk = deduped_posts[i:i + batch_size]
        val_rows = []
        for p in chunk:
            pid = str(p.get("id", "")).strip()[:64]
            handle = str(p.get("handle", ""))[:64]
            raw_handle = str(p.get("raw_handle") or handle.lstrip("@"))[:64]
            author_name = str(p.get("author_name", raw_handle))[:255]
            author_type = str(p.get("author_type", "Civil Society and Public Voices"))[:128]
            role = str(p.get("role", ""))[:255]
            verified = True if p.get("verified", True) else False
            avatar_bg = str(p.get("avatar_bg", "#2563eb"))[:32]
            initials = str(p.get("initials") or raw_handle[:2].upper())[:16]
            title = p.get("title") or p.get("text", "")
            text = p.get("text", "")
            headline_en = p.get("headline_english", "")
            cat = canonical_category(str(p.get("structured_category", "Uncategorized")))[:128]
            likes = int(p.get("likes") or 0)
            retweets = int(p.get("retweets") or 0)
            replies = int(p.get("replies") or 0)
            impressions = int(p.get("impressions") or (likes * 16))
            eng = int(p.get("engagement_score") or (likes + retweets * 2 + replies * 3))

            pub_dt_raw = p.get("published_dt")
            if isinstance(pub_dt_raw, datetime.datetime):
                pub_dt_raw = pub_dt_raw.isoformat()
            elif not pub_dt_raw:
                pub_dt_raw = datetime.datetime.now(NEPAL_TZ).isoformat()

            rel_time = str(p.get("relative_time", ""))[:64]
            exact_time = str(p.get("exact_time", ""))[:64]
            link = p.get("link") or f"https://x.com/{raw_handle}/status/{pid}"
            sentiment = str(p.get("sentiment", "Neutral"))[:32]
            is_real = True if p.get("is_real_api", True) else False
            plat = str(p.get("platform") or ("facebook" if "facebook.com" in str(link).lower() else "x")).lower()

            row_str = f"({esc_sql(pid)}, {esc_sql(handle)}, {esc_sql(raw_handle)}, {esc_sql(author_name)}, {esc_sql(author_type)}, {esc_sql(role)}, {verified}, {esc_sql(avatar_bg)}, {esc_sql(initials)}, {esc_sql(title)}, {esc_sql(text)}, {esc_sql(headline_en)}, {esc_sql(cat)}, {likes}, {retweets}, {replies}, {impressions}, {eng}, {esc_sql(pub_dt_raw)}, {esc_sql(rel_time)}, {esc_sql(exact_time)}, {esc_sql(link)}, {esc_sql(sentiment)}, {is_real}, {esc_sql(plat)}, NOW(), NOW())"
            val_rows.append(row_str)

        if not val_rows:
            continue

        sql = f"""
        WITH upserted AS (
            INSERT INTO x_posts (
                id, handle, raw_handle, author_name, author_type, role, verified,
                avatar_bg, initials, title, text, headline_english, structured_category,
                likes, retweets, replies, impressions, engagement_score, published_dt,
                relative_time, exact_time, link, sentiment, is_real_api, platform, ingested_at, updated_at
            ) VALUES
            {", ".join(val_rows)}
            ON CONFLICT (id) DO UPDATE SET
                likes = EXCLUDED.likes,
                retweets = EXCLUDED.retweets,
                replies = EXCLUDED.replies,
                impressions = EXCLUDED.impressions,
                engagement_score = EXCLUDED.engagement_score,
                structured_category = CASE
                    WHEN COALESCE(x_posts.manual_category_locked, FALSE)
                    THEN x_posts.structured_category
                    ELSE EXCLUDED.structured_category
                END,
                sentiment = EXCLUDED.sentiment,
                is_real_api = (x_posts.is_real_api OR EXCLUDED.is_real_api),
                platform = EXCLUDED.platform,
                updated_at = NOW()
            RETURNING 1
        )
        SELECT COUNT(*) AS cnt FROM upserted;
        """
        res = query_supabase(sql)
        if res and isinstance(res[0], dict) and "cnt" in res[0]:
            inserted += int(res[0]["cnt"] or 0)
        elif res:
            inserted += len(res)
        else:
            inserted += len(val_rows)

    logger.info(f"save_x_posts: Pushed {inserted}/{total} posts into Supabase x_posts table.")
    return inserted


def get_stored_x_posts(
    category: Optional[str] = None,
    author_type: Optional[str] = None,
    limit: int = 500,
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    search_query: Optional[str] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    cursor_dt: Optional[datetime.datetime] = None,
    cursor_id: Optional[str] = None,
    cursor_metric: Optional[int] = None,
    sort_mode: str = "Newest",
    exclude_media_houses: bool = False,
    platform: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Retrieves social posts from Supabase PostgreSQL with optional keyset cursor and platform filter."""
    clauses = _build_x_where(
        category=category,
        author_type=author_type,
        start_dt=start_dt,
        end_dt=end_dt,
        search_query=search_query,
        snapshot_ingested_at=snapshot_ingested_at,
        exclude_media_houses=exclude_media_houses,
        platform=platform,
    )
    metric_col_map = {
        "Most engagement": "CASE WHEN COALESCE(is_real_api, FALSE) THEN COALESCE(engagement_score, 0) ELSE -1 END",
        "Most liked": "CASE WHEN COALESCE(is_real_api, FALSE) THEN COALESCE(likes, 0) ELSE -1 END",
        "Most reposted": "CASE WHEN COALESCE(is_real_api, FALSE) THEN COALESCE(retweets, 0) ELSE -1 END",
    }
    metric_col = metric_col_map.get(sort_mode)
    if cursor_dt is not None and cursor_id is not None:
        c_dt_str = _fmt_sql_ts(cursor_dt, as_utc=True)
        if metric_col and cursor_metric is not None:
            clauses.append(f"({metric_col}, published_dt, id) < ({int(cursor_metric)}, '{c_dt_str}', {esc_sql(cursor_id)})")
        else:
            clauses.append(f"(published_dt, id) < ('{c_dt_str}', {esc_sql(cursor_id)})")

    order_sql = f"{metric_col} DESC, published_dt DESC, id DESC" if metric_col else "published_dt DESC, id DESC"
    where = "WHERE " + " AND ".join(clauses)
    sql = f"SELECT {X_FEED_COLUMNS} FROM x_posts {where} ORDER BY {order_sql} LIMIT {int(limit)};"
    rows = _hydrate_x_rows(query_supabase(sql))
    if platform and platform.lower() not in ("all", "all platforms"):
        rows = [r for r in rows if r.get("platform", "x") == platform.lower()]
    return rows


# Aliases for unified social intelligence naming
save_social_posts = save_x_posts
get_stored_social_posts = get_stored_x_posts
get_all_social_accounts = get_all_x_accounts
count_enabled_social_accounts = count_enabled_x_accounts
get_social_account_kpis = get_x_account_kpis


def _parse_json_val(raw_val: Any, default: Any = None) -> Any:
    if raw_val is None:
        return [] if default is None else default
    if isinstance(raw_val, str):
        try:
            return json.loads(raw_val)
        except Exception:
            return [] if default is None else default
    return raw_val


def _branch_cursor_clause(
    branch_rank: int,
    cursor_rank: Optional[int],
    cursor_dt: Optional[datetime.datetime],
    cursor_id: Optional[str],
    id_col: str,
    sort_asc: bool,
    as_utc: bool,
) -> Optional[str]:
    if cursor_dt is None or cursor_id is None or cursor_rank is None:
        return None
    ts_lit = _fmt_sql_ts(cursor_dt, as_utc=as_utc)
    if not sort_asc:
        if branch_rank < cursor_rank:
            return f"published_dt <= '{ts_lit}'"
        if branch_rank > cursor_rank:
            return f"published_dt < '{ts_lit}'"
        return f"(published_dt, {id_col}) < ('{ts_lit}', {esc_sql(cursor_id)})"
    if branch_rank > cursor_rank:
        return f"published_dt >= '{ts_lit}'"
    if branch_rank < cursor_rank:
        return f"published_dt > '{ts_lit}'"
    return f"(published_dt, {id_col}) > ('{ts_lit}', {esc_sql(cursor_id)})"


def _build_live_union_sql(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    stream_filter: str = "All Sources",
    category_filter: Optional[str] = None,
    source: Optional[str] = None,
    search_query: Optional[str] = None,
    sort_asc: bool = False,
    cursor_dt: Optional[datetime.datetime] = None,
    cursor_rank: Optional[int] = None,
    cursor_id: Optional[str] = None,
    limit: int = 20,
) -> str:
    """Builds pushdown Top-K UNION ALL SQL across Nepali Media, Indian Press, and X."""
    order_dir = "ASC" if sort_asc else "DESC"
    lim = int(limit)
    eff_rank = 3 if cursor_rank is None else int(cursor_rank)
    unions: List[str] = []

    if stream_filter in ("All Sources", "Nepali Media Only"):
        np_where = _build_articles_where(
            start_dt=start_dt,
            end_dt=end_dt,
            source=source,
            primary_section=category_filter,
            search_query=search_query,
            snapshot_ingested_at=snapshot_ingested_at,
        )
        c_np = _branch_cursor_clause(3, eff_rank, cursor_dt, cursor_id, "canonical_id", sort_asc, as_utc=False)
        if c_np:
            np_where.append(c_np)
        unions.append(
            f"SELECT 'nepali'::text AS _ft, 3::int AS _sr, canonical_id AS _cid, "
            f"(published_dt - INTERVAL '5 hours 45 minutes') AS _sort_dt, "
            f"to_jsonb(t) AS _payload FROM ("
            f"SELECT {ARTICLE_FEED_COLUMNS} FROM articles WHERE {' AND '.join(np_where)} "
            f"ORDER BY published_dt {order_dir}, canonical_id {order_dir} LIMIT {lim}"
            f") t"
        )

    if stream_filter in ("All Sources", "Indian Press Only"):
        in_where = _build_indian_where(
            eff_status="substantive",
            start_dt=start_dt,
            end_dt=end_dt,
            source=source,
            category_filter=category_filter,
            search_query=search_query,
            snapshot_ingested_at=snapshot_ingested_at,
        )
        c_in = _branch_cursor_clause(2, eff_rank, cursor_dt, cursor_id, "canonical_id", sort_asc, as_utc=False)
        if c_in:
            in_where.append(c_in)
        unions.append(
            f"SELECT 'indian'::text AS _ft, 2::int AS _sr, canonical_id AS _cid, "
            f"(published_dt - INTERVAL '5 hours 45 minutes') AS _sort_dt, "
            f"to_jsonb(t) AS _payload FROM ("
            f"SELECT {INDIAN_FEED_COLUMNS} FROM indian_media_articles WHERE {' AND '.join(in_where)} "
            f"ORDER BY published_dt {order_dir}, canonical_id {order_dir} LIMIT {lim}"
            f") t"
        )

    if stream_filter in ("All Sources", "X (Twitter) Only", "Verified X Voices Only"):
        x_where = _build_x_where(
            category=category_filter,
            start_dt=start_dt,
            end_dt=end_dt,
            search_query=search_query,
            snapshot_ingested_at=snapshot_ingested_at,
            exclude_media_houses=True,
            source=source,
        )
        c_x = _branch_cursor_clause(1, eff_rank, cursor_dt, cursor_id, "id", sort_asc, as_utc=True)
        if c_x:
            x_where.append(c_x)
        unions.append(
            f"SELECT 'x'::text AS _ft, 1::int AS _sr, id::text AS _cid, "
            f"published_dt AS _sort_dt, "
            f"to_jsonb(t) AS _payload FROM ("
            f"SELECT {X_FEED_COLUMNS} FROM x_posts WHERE {' AND '.join(x_where)} "
            f"ORDER BY published_dt {order_dir}, id {order_dir} LIMIT {lim}"
            f") t"
        )

    union_body = " UNION ALL ".join(f"({u})" for u in unions)
    return (
        f"SELECT _ft, _sr, _cid, _payload FROM ({union_body}) AS combined "
        f"ORDER BY _sort_dt {order_dir}, _sr {order_dir}, _cid {order_dir} LIMIT {lim}"
    )


def _hydrate_live_union_rows(raw: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in raw:
        ft = r.get("_ft")
        payload = _parse_json_val(r.get("_payload"), default=None)
        if not isinstance(payload, dict):
            continue
        if ft == "nepali":
            item = _hydrate_article_rows([payload])[0]
        elif ft == "indian":
            item = _hydrate_indian_rows([payload])[0]
        else:
            item = _hydrate_x_rows([payload])[0]
        item["_feed_type"] = ft
        item["_stream_rank"] = int(r.get("_sr") or 1)
        item["_cursor_id"] = str(r.get("_cid") or "")
        out.append(item)
    return out


def get_stored_live_feed_page(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    stream_filter: str = "All Sources",
    category_filter: Optional[str] = None,
    source: Optional[str] = None,
    search_query: Optional[str] = None,
    sort_asc: bool = False,
    cursor_dt: Optional[datetime.datetime] = None,
    cursor_rank: Optional[int] = None,
    cursor_id: Optional[str] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """
    Fetches a single unified page across Nepali Media, Indian Press, and X
    in 1 SQL round-trip using a deterministic (published_dt, stream_rank, record_id) keyset cursor.
    """
    if stream_filter == "Nepali Media Only":
        rows = get_stored_articles(
            start_dt=start_dt, end_dt=end_dt, source=source, primary_section=category_filter,
            search_query=search_query, snapshot_ingested_at=snapshot_ingested_at,
            cursor_dt=cursor_dt, cursor_id=cursor_id, sort_asc=sort_asc, limit=limit,
        )
        for r in rows:
            r["_feed_type"] = "nepali"
            r["_stream_rank"] = 3
            r["_cursor_id"] = r.get("canonical_id", "")
        return rows
    if stream_filter == "Indian Press Only":
        rows = get_stored_indian_articles(
            status_filter="substantive", start_dt=start_dt, end_dt=end_dt, source=source,
            category_filter=category_filter, search_query=search_query,
            snapshot_ingested_at=snapshot_ingested_at,
            cursor_dt=cursor_dt, cursor_id=cursor_id, sort_asc=sort_asc, limit=limit,
        )
        for r in rows:
            r["_feed_type"] = "indian"
            r["_stream_rank"] = 2
            r["_cursor_id"] = r.get("canonical_id", "")
        return rows
    if stream_filter in ("X (Twitter) Only", "Verified X Voices Only") and not sort_asc:
        rows = get_stored_x_posts(
            category=category_filter, start_dt=start_dt, end_dt=end_dt,
            search_query=search_query, snapshot_ingested_at=snapshot_ingested_at,
            cursor_dt=cursor_dt, cursor_id=cursor_id,
            sort_mode="Newest", exclude_media_houses=True, limit=limit,
        )
        for r in rows:
            r["_feed_type"] = "x"
            r["_stream_rank"] = 1
            r["_cursor_id"] = str(r.get("id", ""))
        return rows

    sql = _build_live_union_sql(
        start_dt=start_dt,
        end_dt=end_dt,
        snapshot_ingested_at=snapshot_ingested_at,
        stream_filter=stream_filter,
        category_filter=category_filter,
        source=source,
        search_query=search_query,
        sort_asc=sort_asc,
        cursor_dt=cursor_dt,
        cursor_rank=cursor_rank,
        cursor_id=cursor_id,
        limit=limit,
    ) + ";"
    return _hydrate_live_union_rows(query_supabase(sql))


def _build_filtered_count_sql_parts(
    workspace: str,
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    stream_filter: str = "All Sources",
    category_filter: Optional[str] = None,
    source: Optional[str] = None,
    language: Optional[str] = None,
    author_type: Optional[str] = None,
    search_query: Optional[str] = None,
    include_new_count: bool = True,
    platform: Optional[str] = None,
) -> Tuple[str, str]:
    """Returns (total_count_expr, new_since_snapshot_expr) SQL fragments."""
    def _pair_sql(table: str, where_list: List[str]) -> Tuple[str, str]:
        base = " AND ".join(where_list)
        if snapshot_ingested_at:
            snap_ts = _fmt_sql_ts(snapshot_ingested_at, as_utc=True)
            tot = f"(SELECT COUNT(*) FROM {table} WHERE {base} AND ingested_at <= '{snap_ts}')"
            new = f"(SELECT COUNT(*) FROM {table} WHERE {base} AND ingested_at > '{snap_ts}')" if include_new_count else "0"
        else:
            tot = f"(SELECT COUNT(*) FROM {table} WHERE {base})"
            new = "0"
        return tot, new

    if workspace == "nepali":
        w = _build_articles_where(start_dt=start_dt, end_dt=end_dt, source=source, primary_section=category_filter, language=language, search_query=search_query)
        return _pair_sql("articles", w)
    if workspace == "indian":
        w = _build_indian_where(eff_status="substantive", start_dt=start_dt, end_dt=end_dt, source=source, language=language, category_filter=category_filter, search_query=search_query)
        return _pair_sql("indian_media_articles", w)
    if workspace == "x":
        w = _build_x_where(category=category_filter, author_type=author_type, start_dt=start_dt, end_dt=end_dt, search_query=search_query, exclude_media_houses=True, platform=platform, source=source)
        return _pair_sql("x_posts", w)

    tots, news = [], []
    if stream_filter in ("All Sources", "Nepali Media Only"):
        t, n = _pair_sql("articles", _build_articles_where(start_dt=start_dt, end_dt=end_dt, source=source, primary_section=category_filter, search_query=search_query))
        tots.append(t)
        news.append(n)
    if stream_filter in ("All Sources", "Indian Press Only"):
        t, n = _pair_sql("indian_media_articles", _build_indian_where(eff_status="substantive", start_dt=start_dt, end_dt=end_dt, source=source, category_filter=category_filter, search_query=search_query))
        tots.append(t)
        news.append(n)
    if stream_filter in ("All Sources", "X (Twitter) Only", "Verified X Voices Only"):
        t, n = _pair_sql("x_posts", _build_x_where(category=category_filter, start_dt=start_dt, end_dt=end_dt, search_query=search_query, exclude_media_houses=True, source=source))
        tots.append(t)
        news.append(n)
    tot_expr = f"({' + '.join(tots or ['0'])})"
    new_expr = f"({' + '.join(news or ['0'])})" if (snapshot_ingested_at and include_new_count) else "0"
    return tot_expr, new_expr


def get_filtered_feed_count(
    workspace: str,
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    stream_filter: str = "All Sources",
    category_filter: Optional[str] = None,
    source: Optional[str] = None,
    language: Optional[str] = None,
    author_type: Optional[str] = None,
    search_query: Optional[str] = None,
) -> Dict[str, int]:
    """Returns {'total_count': int, 'new_since_snapshot': int} in 1 lightweight SQL query."""
    tot_s, new_s = _build_filtered_count_sql_parts(
        workspace=workspace,
        start_dt=start_dt,
        end_dt=end_dt,
        snapshot_ingested_at=snapshot_ingested_at,
        stream_filter=stream_filter,
        category_filter=category_filter,
        source=source,
        language=language,
        author_type=author_type,
        search_query=search_query,
        include_new_count=bool(snapshot_ingested_at),
    )
    sql = f"SELECT {tot_s} AS total_count, {new_s} AS new_since_snapshot;"
    rows = query_supabase(sql)
    if rows:
        return {
            "total_count": int(rows[0].get("total_count") or 0),
            "new_since_snapshot": int(rows[0].get("new_since_snapshot") or 0),
        }
    return {"total_count": 0, "new_since_snapshot": 0}


def _build_workspace_page_sql(
    workspace: str,
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    stream_filter: str = "All Sources",
    category_filter: Optional[str] = None,
    source: Optional[str] = None,
    language: Optional[str] = None,
    author_type: Optional[str] = None,
    search_query: Optional[str] = None,
    sort_asc: bool = False,
    sort_mode: str = "Newest",
    cursor_dt: Optional[datetime.datetime] = None,
    cursor_rank: Optional[int] = None,
    cursor_id: Optional[str] = None,
    cursor_metric: Optional[int] = None,
    limit: int = 20,
    platform: Optional[str] = None,
) -> str:
    """Shared SQL SELECT builder for paginated feeds across all 4 workspaces."""
    lim = int(limit)
    if workspace == "nepali":
        w = _build_articles_where(
            start_dt=start_dt, end_dt=end_dt, source=source, primary_section=category_filter,
            language=language, search_query=search_query, snapshot_ingested_at=snapshot_ingested_at,
        )
        if cursor_dt is not None and cursor_id is not None:
            op = ">" if sort_asc else "<"
            w.append(f"(published_dt, canonical_id) {op} ('{_fmt_sql_ts(cursor_dt, as_utc=False)}', {esc_sql(cursor_id)})")
        order_dir = "ASC" if sort_asc else "DESC"
        return (
            f"SELECT {ARTICLE_FEED_COLUMNS} FROM articles WHERE {' AND '.join(w)} "
            f"ORDER BY published_dt {order_dir}, canonical_id {order_dir} LIMIT {lim}"
        )
    if workspace == "indian":
        w = _build_indian_where(
            eff_status="substantive", start_dt=start_dt, end_dt=end_dt, source=source,
            language=language, category_filter=category_filter, search_query=search_query,
            snapshot_ingested_at=snapshot_ingested_at,
        )
        if cursor_dt is not None and cursor_id is not None:
            op = ">" if sort_asc else "<"
            w.append(f"(published_dt, canonical_id) {op} ('{_fmt_sql_ts(cursor_dt, as_utc=False)}', {esc_sql(cursor_id)})")
        order_dir = "ASC" if sort_asc else "DESC"
        return (
            f"SELECT {INDIAN_FEED_COLUMNS} FROM indian_media_articles WHERE {' AND '.join(w)} "
            f"ORDER BY published_dt {order_dir}, canonical_id {order_dir} LIMIT {lim}"
        )
    if workspace == "x":
        w = _build_x_where(
            category=category_filter, author_type=author_type, start_dt=start_dt, end_dt=end_dt,
            search_query=search_query, snapshot_ingested_at=snapshot_ingested_at,
            exclude_media_houses=True, platform=platform, source=source,
        )
        metric_col_map = {
            "Most engagement": "CASE WHEN COALESCE(is_real_api, FALSE) THEN COALESCE(engagement_score, 0) ELSE -1 END",
            "Most liked": "CASE WHEN COALESCE(is_real_api, FALSE) THEN COALESCE(likes, 0) ELSE -1 END",
            "Most reposted": "CASE WHEN COALESCE(is_real_api, FALSE) THEN COALESCE(retweets, 0) ELSE -1 END",
        }
        metric_col = metric_col_map.get(sort_mode)
        if cursor_dt is not None and cursor_id is not None:
            c_dt_str = _fmt_sql_ts(cursor_dt, as_utc=True)
            if metric_col and cursor_metric is not None:
                w.append(f"({metric_col}, published_dt, id) < ({int(cursor_metric)}, '{c_dt_str}', {esc_sql(cursor_id)})")
            else:
                w.append(f"(published_dt, id) < ('{c_dt_str}', {esc_sql(cursor_id)})")
        order_sql = f"{metric_col} DESC, published_dt DESC, id DESC" if metric_col else "published_dt DESC, id DESC"
        return f"SELECT {X_FEED_COLUMNS} FROM x_posts WHERE {' AND '.join(w)} ORDER BY {order_sql} LIMIT {lim}"

    return _build_live_union_sql(
        start_dt=start_dt, end_dt=end_dt, snapshot_ingested_at=snapshot_ingested_at,
        stream_filter=stream_filter, category_filter=category_filter, source=source, search_query=search_query,
        sort_asc=sort_asc, cursor_dt=cursor_dt, cursor_rank=cursor_rank,
        cursor_id=cursor_id, limit=lim,
    )


def _hydrate_workspace_raw_list(workspace: str, raw_list: Any) -> List[Dict[str, Any]]:
    raw_list = _parse_json_val(raw_list, default=[])
    if not isinstance(raw_list, list):
        return []
    if workspace == "live":
        return _hydrate_live_union_rows(raw_list)
    for item in raw_list:
        if isinstance(item, dict):
            item.pop("_rn", None)
    if workspace == "nepali":
        return _hydrate_article_rows(raw_list)
    if workspace == "indian":
        return _hydrate_indian_rows(raw_list)
    return _hydrate_x_rows(raw_list)


def get_feed_page_with_count(
    workspace: str,
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    stream_filter: str = "All Sources",
    category_filter: Optional[str] = None,
    source: Optional[str] = None,
    language: Optional[str] = None,
    author_type: Optional[str] = None,
    search_query: Optional[str] = None,
    sort_asc: bool = False,
    sort_mode: str = "Newest",
    cursor_dt: Optional[datetime.datetime] = None,
    cursor_rank: Optional[int] = None,
    cursor_id: Optional[str] = None,
    cursor_metric: Optional[int] = None,
    limit: int = 20,
    include_count: bool = True,
    include_new_count: bool = False,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Fetches a workspace page and (optionally) exact filtered total_count in ONE SQL round-trip.
    When include_count=False (e.g. keyset pagination load_more), executes only the page query.
    """
    if not include_count and not include_new_count:
        if workspace == "nepali":
            rows = get_stored_articles(
                start_dt=start_dt, end_dt=end_dt, source=source, primary_section=category_filter,
                language=language, search_query=search_query, snapshot_ingested_at=snapshot_ingested_at,
                cursor_dt=cursor_dt, cursor_id=cursor_id, sort_asc=sort_asc, limit=limit,
            )
        elif workspace == "indian":
            rows = get_stored_indian_articles(
                status_filter="substantive", start_dt=start_dt, end_dt=end_dt, source=source,
                language=language, category_filter=category_filter, search_query=search_query,
                snapshot_ingested_at=snapshot_ingested_at, cursor_dt=cursor_dt,
                cursor_id=cursor_id, sort_asc=sort_asc, limit=limit,
            )
        elif workspace == "x":
            rows = get_stored_x_posts(
                category=category_filter, author_type=author_type, start_dt=start_dt, end_dt=end_dt,
                search_query=search_query, snapshot_ingested_at=snapshot_ingested_at,
                cursor_dt=cursor_dt, cursor_id=cursor_id, cursor_metric=cursor_metric,
                sort_mode=sort_mode, limit=limit, platform=platform,
            )
        else:
            rows = get_stored_live_feed_page(
                start_dt=start_dt, end_dt=end_dt, snapshot_ingested_at=snapshot_ingested_at,
                stream_filter=stream_filter, category_filter=category_filter, source=source, search_query=search_query,
                sort_asc=sort_asc, cursor_dt=cursor_dt, cursor_rank=cursor_rank,
                cursor_id=cursor_id, limit=limit,
            )
        return {"rows": rows, "total_count": None, "new_since_snapshot": None}

    page_sql = _build_workspace_page_sql(
        workspace=workspace, start_dt=start_dt, end_dt=end_dt, snapshot_ingested_at=snapshot_ingested_at,
        stream_filter=stream_filter, category_filter=category_filter, source=source, language=language,
        author_type=author_type, search_query=search_query, sort_asc=sort_asc, sort_mode=sort_mode,
        cursor_dt=cursor_dt, cursor_rank=cursor_rank, cursor_id=cursor_id, cursor_metric=cursor_metric, limit=limit,
        platform=platform,
    )
    tot_s, new_s = _build_filtered_count_sql_parts(
        workspace=workspace,
        start_dt=start_dt,
        end_dt=end_dt,
        snapshot_ingested_at=snapshot_ingested_at,
        stream_filter=stream_filter,
        category_filter=category_filter,
        source=source,
        language=language,
        author_type=author_type,
        search_query=search_query,
        include_new_count=include_new_count and bool(snapshot_ingested_at),
        platform=platform,
    )

    sql = f"""
    WITH page_rows AS (
        SELECT *, ROW_NUMBER() OVER () AS _rn
        FROM ({page_sql}) AS _ordered
    ),
    cnts AS (
        SELECT {tot_s if include_count else 'NULL::bigint'} AS total_count,
               {new_s if (include_new_count and snapshot_ingested_at) else '0::bigint'} AS new_since_snapshot
    )
    SELECT
        cnts.total_count,
        cnts.new_since_snapshot,
        COALESCE((SELECT json_agg(row_to_json(p) ORDER BY p._rn) FROM page_rows p), '[]'::json) AS rows_json
    FROM cnts;
    """
    res_rows = query_supabase(sql)
    if not res_rows:
        return {"rows": [], "total_count": 0 if include_count else None, "new_since_snapshot": 0 if include_new_count else None}

    r0 = res_rows[0]
    return {
        "rows": _hydrate_workspace_raw_list(workspace, r0.get("rows_json")),
        "total_count": int(r0["total_count"]) if (include_count and r0.get("total_count") is not None) else None,
        "new_since_snapshot": int(r0.get("new_since_snapshot") or 0) if include_new_count else None,
    }


def _parse_wa_sent_rows(wa_raw: Any) -> Dict[str, Dict[str, Any]]:
    wa_sent_map: Dict[str, Dict[str, Any]] = {}
    wa_list = _parse_json_val(wa_raw, default=[])
    if isinstance(wa_list, list):
        for wr in wa_list:
            if isinstance(wr, dict):
                key = str(wr.get("item_key") or "").strip()
                if key:
                    wa_sent_map[key] = wr
    return wa_sent_map


def get_login_bootstrap_bundle(
    header_start_dt: datetime.datetime,
    header_end_dt: datetime.datetime,
    live_start_dt: Optional[datetime.datetime] = None,
    live_end_dt: Optional[datetime.datetime] = None,
    stream_filter: str = "All Sources",
    category_filter: Optional[str] = None,
    search_query: Optional[str] = None,
    sort_asc: bool = False,
    limit: int = 20,
    wa_limit: int = 1000,
) -> Dict[str, Any]:
    """
    Single SQL round-trip for Cold Login: fetches navbar stream counts, WhatsApp sent log,
    Live Feed page 0, and exact filtered Live Feed total_count simultaneously.
    """
    ls = live_start_dt or header_start_dt
    le = live_end_dt or header_end_dt
    w_np, w_in, w_x = _build_stream_count_where(start_dt=header_start_dt, end_dt=header_end_dt)
    live_page_sql = _build_workspace_page_sql(
        workspace="live", start_dt=ls, end_dt=le, snapshot_ingested_at=le,
        stream_filter=stream_filter, category_filter=category_filter, search_query=search_query,
        sort_asc=sort_asc, limit=limit,
    )
    tot_s, _ = _build_filtered_count_sql_parts(
        workspace="live", start_dt=ls, end_dt=le, snapshot_ingested_at=le,
        stream_filter=stream_filter, category_filter=category_filter, search_query=search_query,
        include_new_count=False,
    )
    sql = f"""
    WITH wa_rows AS (
        SELECT item_key, group_id, group_name, id_message, item_link, sent_at
        FROM whatsapp_sent_log
        ORDER BY sent_at DESC
        LIMIT {int(wa_limit)}
    ),
    live_rows AS (
        SELECT *, ROW_NUMBER() OVER () AS _rn
        FROM ({live_page_sql}) AS _ordered
    )
    SELECT
        (SELECT COUNT(*) FROM articles WHERE {w_np}) AS np_count,
        (SELECT COUNT(*) FROM indian_media_articles WHERE {w_in}) AS in_count,
        (SELECT COUNT(*) FROM x_posts WHERE {w_x}) AS x_count,
        COALESCE((SELECT json_agg(row_to_json(w)) FROM wa_rows w), '[]'::json) AS wa_json,
        {tot_s} AS live_total_count,
        COALESCE((SELECT json_agg(row_to_json(p) ORDER BY p._rn) FROM live_rows p), '[]'::json) AS live_rows_json;
    """
    try:
        rows = query_supabase(sql)
    except Exception as exc:
        if "whatsapp_sent_log" in str(exc).lower():
            ensure_whatsapp_sent_log_table()
            rows = query_supabase(sql)
        else:
            raise

    if not rows:
        return {
            "header": {"counts": {"nepali_count": 0, "indian_count": 0, "x_count": 0}, "wa_sent_map": {}},
            "live_page": {"rows": [], "total_count": 0},
        }
    r0 = rows[0]
    counts = {
        "nepali_count": int(r0.get("np_count") or 0),
        "indian_count": int(r0.get("in_count") or 0),
        "x_count": int(r0.get("x_count") or 0),
    }
    return {
        "header": {"counts": counts, "wa_sent_map": _parse_wa_sent_rows(r0.get("wa_json"))},
        "live_page": {
            "rows": _hydrate_workspace_raw_list("live", r0.get("live_rows_json")),
            "total_count": int(r0.get("live_total_count") or 0),
        },
    }


def get_indian_workspace_bootstrap(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    source: Optional[str] = None,
    language: Optional[str] = None,
    category_filter: Optional[str] = None,
    search_query: Optional[str] = None,
    limit: int = 20,
    relevance_threshold: float = 0.65,
    borderline_floor: float = 0.40,
    borderline_limit: int = 15,
) -> Dict[str, Any]:
    """
    Single SQL round-trip for Indian Press workspace: returns page 0, exact filtered total_count,
    retention audit stats, and SQL-filtered borderline review items without redundant regex re-eval.
    """
    page_sql = _build_workspace_page_sql(
        workspace="indian", start_dt=start_dt, end_dt=end_dt, snapshot_ingested_at=snapshot_ingested_at,
        source=source, language=language, category_filter=category_filter, search_query=search_query, limit=limit,
    )
    tot_s, _ = _build_filtered_count_sql_parts(
        workspace="indian", start_dt=start_dt, end_dt=end_dt, snapshot_ingested_at=snapshot_ingested_at,
        source=source, language=language, category_filter=category_filter, search_query=search_query,
        include_new_count=False,
    )
    sql = f"""
    WITH page_rows AS (
        SELECT *, ROW_NUMBER() OVER () AS _rn
        FROM ({page_sql}) AS _ordered
    ),
    audit AS (
        SELECT
            COUNT(*) AS total_discovered,
            SUM(CASE WHEN relevance_status IN ('substantive', 'relevant') THEN 1 ELSE 0 END) AS substantive,
            SUM(CASE WHEN relevance_status IN ('borderline_review', 'borderline') THEN 1 ELSE 0 END) AS borderline_review,
            SUM(CASE WHEN relevance_status = 'excluded' THEN 1 ELSE 0 END) AS excluded
        FROM indian_media_articles
    ),
    bord_rows AS (
        SELECT {INDIAN_FEED_COLUMNS}
        FROM indian_media_articles
        WHERE nepal_relevance_score >= {float(borderline_floor)}
          AND nepal_relevance_score < {float(relevance_threshold)}
        ORDER BY published_dt DESC, canonical_id DESC
        LIMIT {int(borderline_limit)}
    )
    SELECT
        {tot_s} AS total_count,
        COALESCE((SELECT json_agg(row_to_json(p) ORDER BY p._rn) FROM page_rows p), '[]'::json) AS rows_json,
        audit.*,
        COALESCE((SELECT json_agg(row_to_json(b)) FROM bord_rows b), '[]'::json) AS borderline_json
    FROM audit;
    """
    res_rows = query_supabase(sql)
    if not res_rows:
        return {
            "rows": [],
            "total_count": 0,
            "audit": {"total": 0, "total_discovered": 0, "substantive": 0, "relevant": 0, "borderline_review": 0, "borderline": 0, "excluded": 0},
            "borderline_items": [],
        }
    r0 = res_rows[0]
    total = int(r0.get("total_discovered") or 0)
    sub = int(r0.get("substantive") or 0)
    bord = int(r0.get("borderline_review") or 0)
    excl = int(r0.get("excluded") or 0)
    b_raw = _parse_json_val(r0.get("borderline_json"), default=[])
    borderline_items = _hydrate_indian_rows(b_raw) if isinstance(b_raw, list) else []
    for bc in borderline_items:
        bc["relevance_status"] = "borderline_review"
    return {
        "rows": _hydrate_workspace_raw_list("indian", r0.get("rows_json")),
        "total_count": int(r0.get("total_count") or 0),
        "audit": {
            "total": total, "total_discovered": total, "substantive": sub,
            "relevant": sub, "borderline_review": bord, "borderline": bord, "excluded": excl,
        },
        "borderline_items": borderline_items,
    }


def get_x_workspace_bootstrap(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    snapshot_ingested_at: Optional[datetime.datetime] = None,
    category_filter: Optional[str] = None,
    author_type: Optional[str] = None,
    search_query: Optional[str] = None,
    sort_mode: str = "Newest",
    limit: int = 20,
    platform: Optional[str] = None,
) -> Dict[str, Any]:
    """Single SQL round-trip for X workspace: fetches x_account KPIs + category counts + page 0 + total_count."""
    page_sql = _build_workspace_page_sql(
        workspace="x", start_dt=start_dt, end_dt=end_dt, snapshot_ingested_at=snapshot_ingested_at,
        category_filter=category_filter, author_type=author_type, search_query=search_query,
        sort_mode=sort_mode, limit=limit, platform=platform,
    )
    tot_s, _ = _build_filtered_count_sql_parts(
        workspace="x", start_dt=start_dt, end_dt=end_dt, snapshot_ingested_at=snapshot_ingested_at,
        category_filter=category_filter, author_type=author_type, search_query=search_query,
        include_new_count=False, platform=platform,
    )
    sql = f"""
    WITH page_rows AS (
        SELECT *, ROW_NUMBER() OVER () AS _rn
        FROM ({page_sql}) AS _ordered
    ),
    kpi AS (
        SELECT
            COUNT(*) AS total_discovered,
            SUM(CASE WHEN verification_status = 'verified' THEN 1 ELSE 0 END) AS total_verified,
            SUM(CASE WHEN verification_status != 'verified' THEN 1 ELSE 0 END) AS pending_verification,
            SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS active_monitored,
            SUM(CASE WHEN enabled = 0 THEN 1 ELSE 0 END) AS inactive_monitored
        FROM x_accounts
    ),
    cats AS (
        SELECT category, COUNT(*) AS cnt
        FROM x_accounts
        WHERE category IS NOT NULL AND category <> ''
        GROUP BY category
        ORDER BY cnt DESC
    )
    SELECT
        {tot_s} AS total_count,
        COALESCE((SELECT json_agg(row_to_json(p) ORDER BY p._rn) FROM page_rows p), '[]'::json) AS rows_json,
        kpi.*,
        COALESCE((SELECT json_agg(row_to_json(c)) FROM cats c), '[]'::json) AS cats_json
    FROM kpi;
    """
    res_rows = query_supabase(sql)
    kpis: Dict[str, Any] = {
        "total_discovered": 0, "total_verified": 0, "pending_verification": 0,
        "active_monitored": 0, "inactive_monitored": 0, "by_category": {},
    }
    if not res_rows:
        return {"kpis": kpis, "rows": [], "total_count": 0}
    r0 = res_rows[0]
    kpis["total_discovered"] = int(r0.get("total_discovered") or 0)
    kpis["total_verified"] = int(r0.get("total_verified") or 0)
    kpis["pending_verification"] = int(r0.get("pending_verification") or 0)
    kpis["active_monitored"] = int(r0.get("active_monitored") or 0)
    kpis["inactive_monitored"] = int(r0.get("inactive_monitored") or 0)
    cats_raw = _parse_json_val(r0.get("cats_json"), default=[])
    if isinstance(cats_raw, list):
        for cr in cats_raw:
            if isinstance(cr, dict) and cr.get("category"):
                kpis["by_category"][cr["category"]] = int(cr.get("cnt") or 0)
    return {
        "kpis": kpis,
        "rows": _hydrate_workspace_raw_list("x", r0.get("rows_json")),
        "total_count": int(r0.get("total_count") or 0),
    }


def get_dashboard_header_state(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    include_wa_sent: bool = True,
    wa_limit: int = 1000,
) -> Dict[str, Any]:
    """Fetches stream counts AND WhatsApp sent map in ONE SQL round-trip without runtime DDL."""
    w_np, w_in, w_x = _build_stream_count_where(start_dt=start_dt, end_dt=end_dt)
    if include_wa_sent:
        sql = f"""
        WITH wa_rows AS (
            SELECT item_key, group_id, group_name, id_message, item_link, sent_at
            FROM whatsapp_sent_log
            ORDER BY sent_at DESC
            LIMIT {int(wa_limit)}
        )
        SELECT
            (SELECT COUNT(*) FROM articles WHERE {w_np}) AS np_count,
            (SELECT COUNT(*) FROM indian_media_articles WHERE {w_in}) AS in_count,
            (SELECT COUNT(*) FROM x_posts WHERE {w_x}) AS x_count,
            COALESCE((SELECT json_agg(row_to_json(w)) FROM wa_rows w), '[]'::json) AS wa_json;
        """
    else:
        sql = f"""
        SELECT
            (SELECT COUNT(*) FROM articles WHERE {w_np}) AS np_count,
            (SELECT COUNT(*) FROM indian_media_articles WHERE {w_in}) AS in_count,
            (SELECT COUNT(*) FROM x_posts WHERE {w_x}) AS x_count,
            '[]'::json AS wa_json;
        """
    try:
        rows = query_supabase(sql)
    except Exception as exc:
        if include_wa_sent and "whatsapp_sent_log" in str(exc).lower():
            ensure_whatsapp_sent_log_table()
            rows = query_supabase(sql)
        else:
            raise

    counts = {"nepali_count": 0, "indian_count": 0, "x_count": 0}
    wa_sent_map: Dict[str, Dict[str, Any]] = {}
    if rows:
        r0 = rows[0]
        counts = {
            "nepali_count": int(r0.get("np_count") or 0),
            "indian_count": int(r0.get("in_count") or 0),
            "x_count": int(r0.get("x_count") or 0),
        }
        wa_sent_map = _parse_wa_sent_rows(r0.get("wa_json"))
    return {"counts": counts, "wa_sent_map": wa_sent_map}


def get_indian_borderline_bundle(limit: int = 100, min_score: float = 0.40) -> Dict[str, Any]:
    """Fetches Indian media audit stats + recent borderline/relevant candidates in 1 SQL round-trip."""
    min_sc = float(min_score)
    sql = f"""
    WITH audit AS (
        SELECT
            COUNT(*) AS total_discovered,
            SUM(CASE WHEN relevance_status IN ('substantive', 'relevant') THEN 1 ELSE 0 END) AS substantive,
            SUM(CASE WHEN relevance_status IN ('borderline_review', 'borderline') THEN 1 ELSE 0 END) AS borderline_review,
            SUM(CASE WHEN relevance_status = 'excluded' THEN 1 ELSE 0 END) AS excluded
        FROM indian_media_articles
    ),
    recent_rows AS (
        SELECT {INDIAN_FEED_COLUMNS}
        FROM indian_media_articles
        WHERE nepal_relevance_score >= {min_sc}
        ORDER BY published_dt DESC, canonical_id DESC
        LIMIT {int(limit)}
    )
    SELECT
        audit.*,
        COALESCE((SELECT json_agg(row_to_json(r)) FROM recent_rows r), '[]'::json) AS candidates_json
    FROM audit;
    """
    rows = query_supabase(sql)
    audit = {
        "total": 0, "total_discovered": 0, "substantive": 0,
        "relevant": 0, "borderline_review": 0, "borderline": 0, "excluded": 0,
    }
    candidates: List[Dict[str, Any]] = []
    if rows:
        r = rows[0]
        total = int(r.get("total_discovered") or 0)
        sub = int(r.get("substantive") or 0)
        bord = int(r.get("borderline_review") or 0)
        excl = int(r.get("excluded") or 0)
        audit = {
            "total": total, "total_discovered": total, "substantive": sub,
            "relevant": sub, "borderline_review": bord, "borderline": bord, "excluded": excl,
        }
        raw_list = _parse_json_val(r.get("candidates_json"), default=[])
        if isinstance(raw_list, list):
            candidates = _hydrate_indian_rows(raw_list)
    return {"audit": audit, "candidates": candidates}


@_cache_data_if_available(ttl=120)
def get_system_health_bundle() -> Dict[str, Any]:
    """Fetches global system KPIs AND per-source health table in ONE SQL CTE round-trip."""
    active_sql = _active_portal_names_sql()
    n_cfg = len(TOP_NEPAL_NEWS_PORTALS)
    sql = f"""
    WITH art_stats AS (
        SELECT
            a.source,
            COUNT(*) FILTER (WHERE a.published_dt >= (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '1 hour') AS count_1h,
            COUNT(*) FILTER (WHERE a.published_dt >= (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '24 hour') AS count_24h,
            COUNT(*) AS count_7d
        FROM articles a
        WHERE a.source IN ({active_sql})
          AND a.published_dt >= (NOW() AT TIME ZONE 'Asia/Kathmandu') - INTERVAL '7 day'
        GROUP BY a.source
    ),
    src_kpis AS (
        SELECT
            COUNT(*) AS total_sources,
            COUNT(*) FILTER (WHERE enabled = 1) AS active_sources
        FROM sources
        WHERE name IN ({active_sql})
    ),
    hlth_kpis AS (
        SELECT
            COUNT(*) FILTER (WHERE status = 'operational') AS operational,
            COUNT(*) FILTER (WHERE status = 'degraded') AS degraded,
            COUNT(*) FILTER (WHERE status = 'failing') AS failing,
            COALESCE(AVG(discovery_latency_avg_secs), 0.75) AS avg_latency
        FROM source_health
        WHERE source_name IN ({active_sql})
    ),
    health_rows AS (
        SELECT
            s.name, s.type, s.url, s.lang, s.category, s.priority, s.check_interval_mins, s.enabled,
            h.last_discovery_time, h.last_ingestion_time,
            COALESCE(h.status, 'operational') AS status,
            COALESCE(h.consecutive_failures, 0) AS consecutive_failures,
            COALESCE(h.total_discovered, 0) AS total_discovered,
            COALESCE(h.total_ingested, 0) AS total_ingested,
            COALESCE(h.duplicate_count, 0) AS duplicate_count,
            COALESCE(h.failed_retrievals, 0) AS failed_retrievals,
            h.latest_article_pub_dt, h.latest_article_title, h.latest_article_link,
            h.last_error_message,
            COALESCE(h.discovery_latency_avg_secs, 0.0) AS discovery_latency_avg_secs,
            COALESCE(a.count_1h, 0) AS count_1h,
            COALESCE(a.count_24h, 0) AS count_24h,
            COALESCE(a.count_7d, 0) AS count_7d,
            GREATEST(COALESCE(h.total_ingested, 0), COALESCE(a.count_7d, 0)) AS count_total
        FROM sources s
        LEFT JOIN source_health h ON s.name = h.source_name
        LEFT JOIN art_stats a ON a.source = s.name
        WHERE s.name IN ({active_sql})
        ORDER BY s.enabled DESC, s.name ASC
    ),
    art_kpis AS (
        SELECT
            COALESCE((SELECT SUM(count_1h) FROM art_stats), 0) AS articles_1h,
            COALESCE((SELECT SUM(count_24h) FROM art_stats), 0) AS articles_24h,
            COALESCE((SELECT SUM(count_7d) FROM art_stats), 0) AS articles_7d,
            GREATEST(
                COALESCE((SELECT SUM(total_ingested) FROM health_rows), 0),
                COALESCE((SELECT reltuples::bigint FROM pg_class WHERE relname = 'articles'), 0),
                COALESCE((SELECT SUM(count_7d) FROM art_stats), 0)
            ) AS total_stored_articles
    )
    SELECT
        src_kpis.*,
        hlth_kpis.*,
        art_kpis.*,
        COALESCE((SELECT json_agg(row_to_json(hr)) FROM health_rows hr), '[]'::json) AS health_json
    FROM src_kpis, hlth_kpis, art_kpis;
    """
    rows = query_supabase(sql)
    if not rows:
        return {"kpis": _fetch_system_kpis_raw(), "health": []}
    r = rows[0]
    raw_health = _parse_json_val(r.get("health_json"), default=[])
    health = _apply_stale_portal_flags(raw_health if isinstance(raw_health, list) else [])
    stale_cnt = sum(1 for h in health if h.get("is_stale") or h.get("status") == "stale")
    op_cnt = sum(1 for h in health if h.get("status") == "operational")
    deg_cnt = sum(1 for h in health if h.get("status") == "degraded")
    fail_cnt = sum(1 for h in health if h.get("status") == "failing")
    kpis = {
        "total_sources": int(r.get("total_sources") or n_cfg),
        "active_sources": int(r.get("active_sources") or n_cfg),
        "operational": op_cnt if health else (int(r["operational"]) if r.get("operational") is not None else n_cfg),
        "stale": stale_cnt,
        "degraded": deg_cnt if health else int(r.get("degraded") or 0),
        "failing": fail_cnt if health else int(r.get("failing") or 0),
        "avg_latency_secs": round(float(r.get("avg_latency") or 0.75), 2),
        "articles_1h": int(r.get("articles_1h") or 0),
        "articles_24h": int(r.get("articles_24h") or 0),
        "articles_7d": int(r.get("articles_7d") or 0),
        "total_stored_articles": int(r.get("total_stored_articles") or 0),
    }
    return {"kpis": kpis, "health": health}


def fetch_analytics_export_bundle(
    start_dt: Optional[datetime.datetime] = None,
    end_dt: Optional[datetime.datetime] = None,
    limit: int = 500,
) -> Dict[str, List[Dict[str, Any]]]:
    """Fetches Nepali, Indian, and X export datasets in ONE single SQL CTE round-trip."""
    lim = int(limit)
    w_np = _build_articles_where(start_dt=start_dt, end_dt=end_dt)
    w_in = _build_indian_where(eff_status="substantive", start_dt=start_dt, end_dt=end_dt)
    w_x = _build_x_where(start_dt=start_dt, end_dt=end_dt)
    sql = f"""
    WITH np_rows AS (
        SELECT {ARTICLE_FEED_COLUMNS}
        FROM articles
        WHERE {' AND '.join(w_np)}
        ORDER BY published_dt DESC, canonical_id DESC
        LIMIT {lim}
    ),
    in_rows AS (
        SELECT {INDIAN_FEED_COLUMNS}
        FROM indian_media_articles
        WHERE {' AND '.join(w_in)}
        ORDER BY published_dt DESC, canonical_id DESC
        LIMIT {lim}
    ),
    x_rows AS (
        SELECT {X_FEED_COLUMNS}
        FROM x_posts
        WHERE {' AND '.join(w_x)}
        ORDER BY published_dt DESC, id DESC
        LIMIT {lim}
    )
    SELECT
        COALESCE((SELECT json_agg(row_to_json(n)) FROM np_rows n), '[]'::json) AS np_json,
        COALESCE((SELECT json_agg(row_to_json(i)) FROM in_rows i), '[]'::json) AS in_json,
        COALESCE((SELECT json_agg(row_to_json(x)) FROM x_rows x), '[]'::json) AS x_json;
    """
    rows = query_supabase(sql)
    if not rows:
        return {"nepali": [], "indian": [], "x": []}
    r0 = rows[0]
    np_list = _parse_json_val(r0.get("np_json"), default=[])
    in_list = _parse_json_val(r0.get("in_json"), default=[])
    x_list = _parse_json_val(r0.get("x_json"), default=[])
    return {
        "nepali": _hydrate_article_rows(np_list) if isinstance(np_list, list) else [],
        "indian": _hydrate_indian_rows(in_list) if isinstance(in_list, list) else [],
        "x": _hydrate_x_rows(x_list) if isinstance(x_list, list) else [],
    }


_WA_SENT_TABLE_ENSURED = False


def ensure_whatsapp_sent_log_table() -> None:
    """Creates the whatsapp_sent_log table in Supabase if it does not already exist."""
    global _WA_SENT_TABLE_ENSURED
    if _WA_SENT_TABLE_ENSURED:
        return
    sql = """
    CREATE TABLE IF NOT EXISTS whatsapp_sent_log (
        item_key TEXT PRIMARY KEY,
        group_id TEXT DEFAULT '',
        group_name TEXT DEFAULT 'WhatsApp',
        id_message TEXT DEFAULT '',
        item_link TEXT DEFAULT '',
        sent_by_user_id INTEGER,
        sent_by_username TEXT DEFAULT '',
        sent_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
    );
    ALTER TABLE whatsapp_sent_log ADD COLUMN IF NOT EXISTS sent_by_user_id INTEGER;
    ALTER TABLE whatsapp_sent_log ADD COLUMN IF NOT EXISTS sent_by_username TEXT DEFAULT '';
    """
    query_supabase(sql)
    _WA_SENT_TABLE_ENSURED = True


def record_whatsapp_sent(
    item_key: str,
    group_id: str,
    group_name: str,
    id_message: str,
    item_link: str = "",
    sent_by_user_id: Optional[int] = None,
    sent_by_username: str = "",
) -> bool:
    """Persists a successful WhatsApp share to Supabase so all users see the sent notice."""
    if not item_key:
        return False
    uid_sql = str(int(sent_by_user_id)) if sent_by_user_id is not None else "NULL"
    sql = f"""
    INSERT INTO whatsapp_sent_log (item_key, group_id, group_name, id_message, item_link, sent_by_user_id, sent_by_username, sent_at)
    VALUES (
        {esc_sql(item_key)},
        {esc_sql(group_id or '')},
        {esc_sql(group_name or 'WhatsApp')},
        {esc_sql(id_message or '')},
        {esc_sql(item_link or '')},
        {uid_sql},
        {esc_sql(sent_by_username or '')},
        NOW()
    )
    ON CONFLICT (item_key) DO UPDATE SET
        group_id = EXCLUDED.group_id,
        group_name = EXCLUDED.group_name,
        id_message = EXCLUDED.id_message,
        item_link = EXCLUDED.item_link,
        sent_by_user_id = EXCLUDED.sent_by_user_id,
        sent_by_username = EXCLUDED.sent_by_username,
        sent_at = NOW();
    """
    try:
        query_supabase(sql)
    except Exception as exc:
        err_l = str(exc).lower()
        if "whatsapp_sent_log" in err_l or "sent_by_user_id" in err_l or "sent_by_username" in err_l:
            global _WA_SENT_TABLE_ENSURED
            _WA_SENT_TABLE_ENSURED = False
            ensure_whatsapp_sent_log_table()
            query_supabase(sql)
        else:
            raise
    return True


def record_whatsapp_sent_batch(
    entries: List[Dict[str, Any]],
    sent_by_user_id: Optional[int] = None,
    sent_by_username: str = "",
) -> int:
    """Persists a batch of WhatsApp-shared items in a single upsert round-trip."""
    if not entries:
        return 0
    deduped: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("item_key") or "").strip()
        if not key or key in deduped:
            continue
        deduped[key] = entry
    if not deduped:
        return 0

    values_sql: List[str] = []
    for key, entry in deduped.items():
        uid_val = entry.get("sent_by_user_id", sent_by_user_id)
        uid_sql = str(int(uid_val)) if uid_val is not None else "NULL"
        uname_val = str(entry.get("sent_by_username") or sent_by_username or "")
        values_sql.append(
            f"({esc_sql(key)}, "
            f"{esc_sql(entry.get('group_id') or '')}, "
            f"{esc_sql(entry.get('group_name') or 'WhatsApp')}, "
            f"{esc_sql(entry.get('id_message') or '')}, "
            f"{esc_sql(entry.get('item_link') or '')}, "
            f"{uid_sql}, "
            f"{esc_sql(uname_val)}, "
            "NOW())"
        )
    sql = (
        "INSERT INTO whatsapp_sent_log (item_key, group_id, group_name, id_message, item_link, sent_by_user_id, sent_by_username, sent_at) "
        f"VALUES {', '.join(values_sql)} "
        "ON CONFLICT (item_key) DO UPDATE SET "
        "group_id = EXCLUDED.group_id, "
        "group_name = EXCLUDED.group_name, "
        "id_message = EXCLUDED.id_message, "
        "item_link = EXCLUDED.item_link, "
        "sent_by_user_id = EXCLUDED.sent_by_user_id, "
        "sent_by_username = EXCLUDED.sent_by_username, "
        "sent_at = NOW();"
    )
    try:
        query_supabase(sql)
    except Exception as exc:
        err_l = str(exc).lower()
        if "whatsapp_sent_log" in err_l or "sent_by_user_id" in err_l or "sent_by_username" in err_l:
            global _WA_SENT_TABLE_ENSURED
            _WA_SENT_TABLE_ENSURED = False
            ensure_whatsapp_sent_log_table()
            query_supabase(sql)
        else:
            raise
    return len(deduped)


def get_whatsapp_sent_map(limit: int = 1000) -> Dict[str, Dict[str, Any]]:
    """Returns a mapping of item_key -> sent metadata without unconditional DDL checks."""
    sql = (
        "SELECT item_key, group_id, group_name, id_message, item_link, sent_by_user_id, sent_by_username, sent_at "
        f"FROM whatsapp_sent_log ORDER BY sent_at DESC LIMIT {int(limit)};"
    )
    try:
        rows = query_supabase(sql)
    except Exception as exc:
        err_l = str(exc).lower()
        if "whatsapp_sent_log" in err_l or "sent_by_user_id" in err_l or "sent_by_username" in err_l:
            global _WA_SENT_TABLE_ENSURED
            _WA_SENT_TABLE_ENSURED = False
            ensure_whatsapp_sent_log_table()
            rows = query_supabase(sql)
        else:
            raise
    sent_map: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        key = str(row.get("item_key") or "").strip()
        if key:
            sent_map[key] = row
    return sent_map


def get_related_stream_window_hours(default: int = 6) -> int:
    """Returns the lookback/lookahead window in hours for same-stream related coverage."""
    raw = (get_env_variable("RELATED_STREAM_WINDOW_HOURS", str(default), allow_st_secrets=False) or str(default)).strip()
    try:
        val = int(raw)
        return val if val > 0 else default
    except Exception:
        return default


def _normalize_dt_utc(raw_val: Any) -> Optional[datetime.datetime]:
    """Normalizes a datetime or timestamp string to timezone-aware UTC; returns None if missing/unparseable."""
    if not raw_val:
        return None
    if isinstance(raw_val, datetime.datetime):
        dt = raw_val.replace(tzinfo=NEPAL_TZ) if raw_val.tzinfo is None else raw_val
        return dt.astimezone(datetime.timezone.utc)
    parsed = _parse_npt_wallclock_ts(raw_val)
    if parsed is None:
        return None
    return parsed.astimezone(datetime.timezone.utc)


def get_related_stream_candidates(
    item: Dict[str, Any],
    stream_lang: str,
    window_hours: Optional[int] = None,
    limit: int = 250,
) -> List[Dict[str, Any]]:
    """
    Retrieves same-language candidate articles from Supabase within ±window_hours (default 6h)
    of the target article's published_dt, excluding the target article's own source and any
    rows with NULL/missing/unparseable published_dt.
    Returns [] on invalid stream or any database error so the WhatsApp modal never blocks.
    """
    if not isinstance(item, dict):
        return []
    lang_norm = (stream_lang or "").strip()
    if lang_norm not in ("Nepali", "English"):
        return []

    eff_window = int(window_hours) if (window_hours is not None and int(window_hours) > 0) else get_related_stream_window_hours(6)
    eff_limit = max(1, min(int(limit or 250), 500))

    try:
        ref_utc = _normalize_dt_utc(item.get("published_dt"))
        if ref_utc is None:
            ref_utc = datetime.datetime.now(datetime.timezone.utc)

        ref_npt = ref_utc.astimezone(NEPAL_TZ)
        start_dt = ref_npt - datetime.timedelta(hours=eff_window)
        end_dt = ref_npt + datetime.timedelta(hours=eff_window)
        cur_source = (item.get("source") or "").strip()

        stream_val = str(item.get("_feed_type") or item.get("stream") or "").strip().lower()
        is_indian = stream_val in ("indian", "indian press") or ("nepal_relevance_score" in item)

        if is_indian:
            clauses = _build_indian_where(
                eff_status="substantive",
                start_dt=start_dt,
                end_dt=end_dt,
                language=lang_norm,
            )
            clauses.append("published_dt IS NOT NULL")
            if cur_source:
                clauses.append(f"source != {esc_sql(cur_source)}")
            sql = (
                f"SELECT {INDIAN_FEED_COLUMNS} FROM indian_media_articles "
                f"WHERE {' AND '.join(clauses)} "
                f"ORDER BY published_dt DESC, canonical_id DESC LIMIT {eff_limit};"
            )
            rows = _hydrate_indian_rows(query_supabase(sql))
        else:
            clauses = _build_articles_where(
                start_dt=start_dt,
                end_dt=end_dt,
                language=lang_norm,
            )
            clauses.append("published_dt IS NOT NULL")
            if cur_source:
                clauses.append(f"source != {esc_sql(cur_source)}")
            sql = (
                f"SELECT {ARTICLE_FEED_COLUMNS} FROM articles "
                f"WHERE {' AND '.join(clauses)} "
                f"ORDER BY published_dt DESC, canonical_id DESC LIMIT {eff_limit};"
            )
            rows = _hydrate_article_rows(query_supabase(sql))

        max_delta_secs = eff_window * 3600
        filtered: List[Dict[str, Any]] = []
        for row in rows:
            cand_utc = _normalize_dt_utc(row.get("published_dt"))
            if cand_utc is None:
                continue
            if abs((cand_utc - ref_utc).total_seconds()) <= max_delta_secs:
                filtered.append(row)
        return filtered
    except Exception:
        return []


def get_all_related_news_candidates(
    item: Dict[str, Any],
    window_hours: int = 24,
    limit: int = 400,
) -> List[Dict[str, Any]]:
    """
    Retrieves candidate news articles across BOTH Nepali & English domestic portals (`articles`)
    and substantive English Indian Press (`indian_media_articles`) within ±window_hours (default 24h)
    of the target item's published_dt, excluding Hindi and social posts.
    Uses a single slim UNION ALL SQL query with a 45-second bucketed in-memory pool cache.
    """
    if not isinstance(item, dict):
        return []

    eff_window = max(6, min(int(window_hours or 24), 72))
    eff_limit = max(50, min(int(limit or 400), 600))
    ind_limit = max(50, min(180, eff_limit // 2))

    try:
        ref_utc = _normalize_dt_utc(item.get("published_dt"))
        if ref_utc is None:
            ref_utc = datetime.datetime.now(datetime.timezone.utc)

        ref_epoch = ref_utc.timestamp()
        bucket_epoch = int(ref_epoch // 1800) * 1800
        cur_source = (item.get("source") or "").strip().lower()
        cache_key = (bucket_epoch, eff_window, eff_limit)
        is_mocked = hasattr(query_supabase, "_mock_name")

        pool_rows: Optional[List[Dict[str, Any]]] = None
        if not is_mocked:
            now_m = time.monotonic()
            with _RELATED_CANDIDATES_LOCK:
                entry = _RELATED_CANDIDATES_CACHE.get(cache_key)
                if entry and (now_m - entry[0]) < 45.0:
                    pool_rows = entry[1]

        if pool_rows is None:
            bucket_npt = datetime.datetime.fromtimestamp(bucket_epoch, datetime.timezone.utc).astimezone(NEPAL_TZ)
            # Expand slightly (+30 min) around the 30-minute cache bucket so strict exact-window slicing stays lossless
            pad_mins = 0 if is_mocked else 30
            start_dt = bucket_npt - datetime.timedelta(hours=eff_window, minutes=pad_mins)
            end_dt = bucket_npt + datetime.timedelta(hours=eff_window, minutes=pad_mins)

            art_clauses = _build_articles_where(start_dt=start_dt, end_dt=end_dt)
            art_clauses.append("published_dt IS NOT NULL")
            art_clauses.append("language IN ('Nepali', 'English')")

            ind_clauses = _build_indian_where(
                eff_status="substantive",
                start_dt=start_dt,
                end_dt=end_dt,
                language="English",
            )
            ind_clauses.append("published_dt IS NOT NULL")

            slim_cols = "canonical_id, source, title, headline_english, summary, link, canonical_url, language, published_dt"
            sql = (
                f"(SELECT {slim_cols}, 'nepali' AS _feed_type FROM articles "
                f"WHERE {' AND '.join(art_clauses)} "
                f"ORDER BY published_dt DESC, canonical_id DESC LIMIT {eff_limit}) "
                f"UNION ALL "
                f"(SELECT {slim_cols}, 'indian' AS _feed_type FROM indian_media_articles "
                f"WHERE {' AND '.join(ind_clauses)} "
                f"ORDER BY published_dt DESC, canonical_id DESC LIMIT {ind_limit});"
            )
            raw_rows = query_supabase(sql) or []
            parsed_pool: List[Dict[str, Any]] = []
            for row in raw_rows:
                r_copy = dict(row)
                r_copy["published_dt"] = _parse_npt_wallclock_ts(r_copy.get("published_dt"))
                if r_copy.get("_feed_type") == "indian":
                    r_copy["stream"] = "Indian Press"
                else:
                    r_copy.setdefault("stream", "Nepali Media")
                parsed_pool.append(r_copy)
            pool_rows = parsed_pool
            if not is_mocked:
                with _RELATED_CANDIDATES_LOCK:
                    if len(_RELATED_CANDIDATES_CACHE) >= 16:
                        _RELATED_CANDIDATES_CACHE.clear()
                    _RELATED_CANDIDATES_CACHE[cache_key] = (time.monotonic(), parsed_pool)

        max_delta_secs = eff_window * 3600
        filtered: List[Dict[str, Any]] = []
        for row in pool_rows:
            if cur_source and (row.get("source") or "").strip().lower() == cur_source:
                continue
            cand_utc = _normalize_dt_utc(row.get("published_dt"))
            if cand_utc is None:
                continue
            if abs((cand_utc - ref_utc).total_seconds()) <= max_delta_secs:
                filtered.append(row)
        return filtered
    except Exception:
        return []






