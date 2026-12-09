// Cloudflare Pages Function: full-parity /api/* backend for Nepal Media & Social Monitor

function jsonRes(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", ...headers },
  });
}

async function sbFetch(env, path, opts = {}) {
  const base = (env.SUPABASE_URL || "").replace(/\/+$/, "");
  const key = env.SUPABASE_PUBLISHABLE_KEY || "";
  if (!base || !key) throw new Error("Supabase env vars not configured");
  const resp = await fetch(`${base}/rest/v1/${path}`, {
    method: opts.method || "GET",
    headers: {
      apikey: key,
      Authorization: `Bearer ${key}`,
      "Content-Type": "application/json",
      ...(opts.headers || {}),
    },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (!resp.ok) throw new Error(`Supabase HTTP ${resp.status}`);
  const txt = await resp.text();
  return txt ? JSON.parse(txt) : [];
}

async function signToken(secret, payloadObj) {
  const enc = new TextEncoder();
  const data = btoa(JSON.stringify(payloadObj));
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret || "nsm-fallback-secret"),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sigBuf = await crypto.subtle.sign("HMAC", key, enc.encode(data));
  const sig = btoa(String.fromCharCode(...new Uint8Array(sigBuf)));
  return `${data}.${sig}`;
}

async function verifyToken(secret, token) {
  if (!token || !token.includes(".")) return null;
  const [data, sig] = token.split(".");
  try {
    const enc = new TextEncoder();
    const key = await crypto.subtle.importKey(
      "raw",
      enc.encode(secret || "nsm-fallback-secret"),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["verify"]
    );
    const sigBytes = Uint8Array.from(atob(sig), (c) => c.charCodeAt(0));
    const ok = await crypto.subtle.verify("HMAC", key, sigBytes, enc.encode(data));
    if (!ok) return null;
    const parsed = JSON.parse(atob(data));
    if (parsed.exp && Date.now() > parsed.exp) return null;
    return parsed;
  } catch {
    return null;
  }
}

function getCookie(req, name) {
  const raw = req.headers.get("Cookie") || "";
  for (const part of raw.split(";")) {
    const [k, ...rest] = part.trim().split("=");
    if (k === name) return decodeURIComponent(rest.join("="));
  }
  return "";
}

async function googleTranslateEn(text) {
  const clean = String(text || "").trim();
  if (!clean) return "";
  try {
    const u = `https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=en&dt=t&q=${encodeURIComponent(clean.slice(0, 1800))}`;
    const r = await fetch(u);
    if (!r.ok) return "";
    const d = await r.json();
    if (Array.isArray(d) && Array.isArray(d[0])) {
      return d[0].map((seg) => (Array.isArray(seg) ? seg[0] : "")).join("").trim();
    }
  } catch {
    // ignore
  }
  return "";
}

async function callAiWithFailover(env, messages, maxTokens = 220, temperature = 0.15) {
  const tunnelUrl = (env.LOCAL_AI_BASE_URL || "https://ai.gkshah.com.np/v1").replace(/\/+$/, "");
  const localKey = env.LOCAL_AI_API_KEY || "";
  try {
    const ctrl = new AbortController();
    const t = setTimeout(() => ctrl.abort(), 9000);
    const r1 = await fetch(`${tunnelUrl}/chat/completions`, {
      method: "POST",
      signal: ctrl.signal,
      headers: {
        "Content-Type": "application/json",
        ...(localKey ? { Authorization: `Bearer ${localKey}` } : {}),
      },
      body: JSON.stringify({
        model: "local-gpu-model",
        messages,
        max_tokens: maxTokens,
        temperature,
        chat_template_kwargs: { enable_thinking: false },
        stream: false,
      }),
    });
    clearTimeout(t);
    if (r1.ok) {
      const d1 = await r1.json();
      const txt = (((d1.choices || [])[0] || {}).message || {}).content || "";
      if (txt.trim()) {
        return { ok: true, text: txt.trim(), tier_badge: "Tier 1 · Gemma 4 E2B · Local GPU" };
      }
    }
  } catch {
    // Fall through to Tier 2
  }

  const acct = env.CLOUDFLARE_ACCOUNT_ID || "";
  const tok = env.CLOUDFLARE_AI_API_TOKEN || "";
  if (!acct || !tok) return { ok: false, error: "Tier 1 offline and Tier 2 Cloudflare AI not configured." };

  const models = [
    env.CLOUDFLARE_AI_MODEL || "@cf/google/gemma-4-26b-a4b-it",
    "@cf/qwen/qwen3-30b-a3b-fp8",
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
  ];
  for (const m of models) {
    try {
      const r2 = await fetch(`https://api.cloudflare.com/client/v4/accounts/${acct}/ai/v1/chat/completions`, {
        method: "POST",
        headers: { Authorization: `Bearer ${tok}`, "Content-Type": "application/json" },
        body: JSON.stringify({
          model: m,
          messages,
          max_tokens: maxTokens,
          temperature,
          chat_template_kwargs: { enable_thinking: false },
          stream: false,
        }),
      });
      if (r2.ok) {
        const d2 = await r2.json();
        const txt = (((d2.choices || [])[0] || {}).message || {}).content || "";
        if (txt.trim()) {
          const lbl = m.includes("gemma-4") ? "Gemma 4 26B" : m.includes("qwen3") ? "Qwen3 30B" : "Llama 3.3 70B";
          return { ok: true, text: txt.trim(), tier_badge: `Tier 2 · Cloudflare Workers AI (${lbl})` };
        }
      }
    } catch {
      continue;
    }
  }
  return { ok: false, error: "Both Tier 1 and Tier 2 AI engines are currently unavailable." };
}

export async function onRequest(context) {
  const { request, env } = context;
  const url = new URL(request.url);
  const path = url.pathname.replace(/^\/api\/?/, "");

  if (path === "session" && request.method === "GET") {
    const tok = getCookie(request, "nsm_cf_session");
    const sess = await verifyToken(env.APP_PASSWORD, tok);
    return jsonRes({ authenticated: Boolean(sess), user: sess ? { username: sess.u } : null });
  }

  if (path === "login" && request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const pwd = String(body.password || "");
    const uname = String(body.username || "admin").trim() || "admin";
    if (!env.APP_PASSWORD || pwd !== env.APP_PASSWORD) {
      return jsonRes({ ok: false, error: "Invalid password" }, 401);
    }
    const tok = await signToken(env.APP_PASSWORD, { u: uname, exp: Date.now() + 7 * 86400 * 1000 });
    return jsonRes(
      { ok: true, user: { username: uname } },
      200,
      { "Set-Cookie": `nsm_cf_session=${encodeURIComponent(tok)}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=604800` }
    );
  }

  if (path === "logout" && request.method === "POST") {
    return jsonRes({ ok: true }, 200, {
      "Set-Cookie": "nsm_cf_session=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0",
    });
  }

  const sess = await verifyToken(env.APP_PASSWORD, getCookie(request, "nsm_cf_session"));
  if (!sess) return jsonRes({ error: "Unauthorized" }, 401);

  try {
    if (path === "feeds" && request.method === "GET") {
      const stream = url.searchParams.get("stream") || "live";
      const hours = Math.min(168, Math.max(1, parseInt(url.searchParams.get("hours") || "24", 10)));
      const limit = Math.min(120, Math.max(10, parseInt(url.searchParams.get("limit") || "50", 10)));
      const cat = url.searchParams.get("category") || "";
      const source = url.searchParams.get("source") || "";
      const lang = url.searchParams.get("language") || "";
      const sort = url.searchParams.get("sort") || "newest";
      const q = (url.searchParams.get("q") || "").trim().toLowerCase();

      const sinceIso = new Date(Date.now() - hours * 3600 * 1000).toISOString();
      const orderDir = sort === "oldest" ? "asc" : "desc";
      const colsArt = "canonical_id,source,title,headline_english,summary,link,language,primary_section,published_dt";
      const colsX = "id,author_name,handle,text,link,sentiment,structured_category,published_dt,platform,likes,retweets";
      let items = [];

      if (stream === "live" || stream === "nepali") {
        const np = await sbFetch(
          env,
          `articles?select=${colsArt}&published_dt=gte.${encodeURIComponent(sinceIso)}&order=published_dt.${orderDir}&limit=${limit}`
        );
        items.push(...np.map((r) => ({ ...r, _stream: "Nepali Media" })));
      }
      if (stream === "live" || stream === "indian") {
        const ind = await sbFetch(
          env,
          `indian_media_articles?select=${colsArt},nepal_relevance_score&relevance_status=eq.substantive&published_dt=gte.${encodeURIComponent(sinceIso)}&order=published_dt.${orderDir}&limit=${limit}`
        );
        items.push(...ind.map((r) => ({ ...r, _stream: "Indian Press" })));
      }
      if (stream === "live" || stream === "x") {
        const xp = await sbFetch(
          env,
          `x_posts?select=${colsX}&published_dt=gte.${encodeURIComponent(sinceIso)}&order=published_dt.${orderDir}&limit=${limit}`
        );
        items.push(
          ...xp.map((r) => ({
            ...r,
            _stream: "Social Media",
            title: r.text,
            source: r.author_name || r.handle,
            primary_section: r.structured_category || "Nepal Internal",
          }))
        );
      }

      if (cat && cat !== "All") items = items.filter((i) => (i.primary_section || "") === cat);
      if (source && source !== "All") items = items.filter((i) => (i.source || "") === source);
      if (lang && lang !== "All") items = items.filter((i) => (i.language || "") === lang);
      if (q) {
        items = items.filter((i) =>
          `${i.title || ""} ${i.headline_english || ""} ${i.summary || ""} ${i.source || ""}`.toLowerCase().includes(q)
        );
      }
      items.sort((a, b) =>
        sort === "oldest"
          ? new Date(a.published_dt || 0) - new Date(b.published_dt || 0)
          : new Date(b.published_dt || 0) - new Date(a.published_dt || 0)
      );
      return jsonRes({ items: items.slice(0, limit), total: items.length });
    }

    if (path === "brief" && request.method === "POST") {
      const body = await request.json().catch(() => ({}));
      const itemId = String(body.canonical_id || body.id || "").trim();
      const title = String(body.title || "").trim();
      const summary = String(body.summary || "").trim();
      const source = String(body.source || "News").trim();

      if (itemId) {
        try {
          const cached = await sbFetch(
            env,
            `ai_response_cache?select=response_json&feature=eq.brief&item_id=eq.${encodeURIComponent(itemId)}&order=created_at.desc&limit=1`
          );
          if (cached && cached[0] && cached[0].response_json) {
            const c = cached[0].response_json;
            if (c.headline_english && c.brief) {
              return jsonRes({
                ok: true,
                headline_english: c.headline_english,
                brief: c.brief,
                tier_badge: `${c.engine_label || "AI"} (Cached)`,
              });
            }
          }
        } catch {
          // ignore cache miss
        }
      }

      const aiRes = await callAiWithFailover(
        env,
        [
          {
            role: "system",
            content:
              'You are a senior Nepal geopolitical news editor. Return ONLY valid JSON with keys "headline_english" (max 16 words) and "brief" (exact 2-sentence factual English summary, max 420 chars).',
          },
          { role: "user", content: `Outlet: ${source}\nHeadline: ${title}\nText: ${summary || title}` },
        ],
        210,
        0.1
      );
      if (aiRes.ok) {
        let hl = title;
        let br = aiRes.text;
        try {
          const m = aiRes.text.match(/\{[\s\S]*\}/);
          if (m) {
            const parsed = JSON.parse(m[0]);
            if (parsed.headline_english) hl = parsed.headline_english;
            if (parsed.brief) br = parsed.brief;
          }
        } catch {
          // keep raw
        }
        return jsonRes({ ok: true, headline_english: hl, brief: br, tier_badge: aiRes.tier_badge });
      }

      // Tier 2 MT fallback
      const trHl = await googleTranslateEn(title);
      const trBr = summary ? await googleTranslateEn(summary) : trHl;
      if (trBr) {
        return jsonRes({
          ok: true,
          headline_english: trHl || title,
          brief: trBr,
          tier_badge: "Tier 2+3 · Google Translate",
        });
      }
      return jsonRes({ ok: false, error: aiRes.error || "Brief unavailable" }, 503);
    }

    if (path === "read" && request.method === "POST") {
      const body = await request.json().catch(() => ({}));
      const itemId = String(body.canonical_id || "").trim();
      const stream = String(body.stream || "");
      const tbl = stream === "Indian Press" ? "indian_media_articles" : "articles";
      let fullText = String(body.summary || "");
      let title = String(body.title || "");
      if (itemId) {
        try {
          const rows = await sbFetch(env, `${tbl}?select=title,summary,full_content&canonical_id=eq.${encodeURIComponent(itemId)}&limit=1`);
          if (rows && rows[0]) {
            title = rows[0].title || title;
            fullText = rows[0].full_content || rows[0].summary || fullText;
          }
        } catch {
          // fallback
        }
      }
      let translated = "";
      let tierBadge = "Original Text";
      if (body.translate && /[\u0900-\u097f]/.test(fullText)) {
        translated = await googleTranslateEn(fullText);
        tierBadge = translated ? "Tier 2 · Google Translate" : "Original Text";
      }
      return jsonRes({ ok: true, title, original_text: fullText, translated_text: translated, tier_badge: tierBadge });
    }

    if (path === "qa" && request.method === "POST") {
      const body = await request.json().catch(() => ({}));
      const question = String(body.question || "").trim();
      if (!question) return jsonRes({ ok: false, error: "Empty question" }, 400);
      const np = await sbFetch(env, "articles?select=source,title,headline_english,primary_section&order=published_dt.desc&limit=12");
      const ctx = np.map((r, i) => `[${i + 1}] (${r.source} · ${r.primary_section}) ${r.headline_english || r.title}`).join("\n");
      const aiRes = await callAiWithFailover(
        env,
        [
          {
            role: "system",
            content: "You are the Nepal Intelligence Analyst. Answer concisely using ONLY the numbered evidence below and cite [1], [2].",
          },
          { role: "user", content: `Evidence:\n${ctx}\n\nQuestion: ${question}` },
        ],
        380,
        0.2
      );
      if (!aiRes.ok) return jsonRes({ ok: false, error: aiRes.error }, 503);
      return jsonRes({ ok: true, answer: aiRes.text, tier_badge: aiRes.tier_badge });
    }

    if (path === "analytics" && request.method === "GET") {
      const hours = Math.min(168, Math.max(1, parseInt(url.searchParams.get("hours") || "24", 10)));
      const sinceIso = new Date(Date.now() - hours * 3600 * 1000).toISOString();
      const [np, ind, xp] = await Promise.all([
        sbFetch(env, `articles?select=primary_section&published_dt=gte.${encodeURIComponent(sinceIso)}&limit=300`),
        sbFetch(env, `indian_media_articles?select=primary_section&relevance_status=eq.substantive&published_dt=gte.${encodeURIComponent(sinceIso)}&limit=150`),
        sbFetch(env, `x_posts?select=sentiment,structured_category&published_dt=gte.${encodeURIComponent(sinceIso)}&limit=200`),
      ]);
      const catCounts = {};
      for (const r of [...np, ...ind]) {
        const c = r.primary_section || "Uncategorized";
        catCounts[c] = (catCounts[c] || 0) + 1;
      }
      const sentCounts = {};
      for (const r of xp) {
        const s = r.sentiment || "Neutral";
        sentCounts[s] = (sentCounts[s] || 0) + 1;
      }
      return jsonRes({
        ok: true,
        counts: { nepali: np.length, indian: ind.length, x: xp.length },
        categories: Object.entries(catCounts).map(([category, count]) => ({ category, count })),
        sentiments: Object.entries(sentCounts).map(([sentiment, count]) => ({ sentiment, count })),
      });
    }

    if (path === "health" && request.method === "GET") {
      const [npHealth, indHealth] = await Promise.all([
        sbFetch(env, "source_health?select=source_name,status,last_discovery_time&order=source_name.asc&limit=50"),
        sbFetch(env, "indian_source_health?select=source_name,status,last_discovery_time&order=source_name.asc&limit=50").catch(() => []),
      ]);
      return jsonRes({ ok: true, nepali: npHealth, indian: indHealth });
    }

    if (path === "ntfy" && request.method === "GET") {
      const rows = await sbFetch(env, "ai_response_cache?select=response_json&cache_key=eq.__system_ntfy_config__&limit=1").catch(() => []);
      return jsonRes({ ok: true, config: (rows[0] && rows[0].response_json) || { enabled: false, ntfy_topic_url: "" } });
    }

    if (path === "ntfy" && request.method === "POST") {
      const body = await request.json().catch(() => ({}));
      if (body.test && body.ntfy_topic_url) {
        const r = await fetch(body.ntfy_topic_url, {
          method: "POST",
          headers: { Title: "Nepal Monitor Test Alert", Priority: "high" },
          body: "Mobile push notifications from analysis.gkshah.com.np are working.",
        });
        return jsonRes({ ok: r.ok, status: r.status });
      }
      return jsonRes({ ok: true });
    }

    return jsonRes({ error: "Not found" }, 404);
  } catch (err) {
    return jsonRes({ error: err.message || "Internal error" }, 500);
  }
}
