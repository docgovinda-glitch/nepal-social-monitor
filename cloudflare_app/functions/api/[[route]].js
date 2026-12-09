// Cloudflare Pages Function: unified /api/* backend for Nepal Media & Social Monitor

function jsonRes(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", ...headers },
  });
}

async function sbFetch(env, path) {
  const base = (env.SUPABASE_URL || "").replace(/\/+$/, "");
  const key = env.SUPABASE_PUBLISHABLE_KEY || "";
  if (!base || !key) throw new Error("Supabase env vars not configured");
  const resp = await fetch(`${base}/rest/v1/${path}`, {
    headers: {
      apikey: key,
      Authorization: `Bearer ${key}`,
      "Content-Type": "application/json",
    },
  });
  if (!resp.ok) throw new Error(`Supabase HTTP ${resp.status}`);
  return resp.json();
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

async function callAiWithFailover(env, messages, maxTokens = 220, temperature = 0.15) {
  // Tier 1: Local Vulkan GPU via Cloudflare Tunnel (ai.gkshah.com.np)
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
    // Fall through to Tier 2 Cloudflare Workers AI
  }

  // Tier 2: Cloudflare Workers AI (Gemma 4 26B -> Qwen3 30B -> Llama 3.3 70B)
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

  // Require auth for all data/AI routes
  const sess = await verifyToken(env.APP_PASSWORD, getCookie(request, "nsm_cf_session"));
  if (!sess) return jsonRes({ error: "Unauthorized" }, 401);

  try {
    if (path === "feeds" && request.method === "GET") {
      const stream = url.searchParams.get("stream") || "live";
      const limit = Math.min(60, Math.max(10, parseInt(url.searchParams.get("limit") || "35", 10)));
      const cat = url.searchParams.get("category") || "";
      const q = (url.searchParams.get("q") || "").trim().toLowerCase();

      const colsArt = "canonical_id,source,title,headline_english,summary,link,language,primary_section,published_dt";
      const colsX = "id,author_name,handle,text,link,sentiment,structured_category,published_dt,platform";
      let items = [];

      if (stream === "live" || stream === "nepali") {
        const np = await sbFetch(env, `articles?select=${colsArt}&order=published_dt.desc&limit=${limit}`);
        items.push(...np.map((r) => ({ ...r, _stream: "Nepali Media" })));
      }
      if (stream === "live" || stream === "indian") {
        const ind = await sbFetch(env, `indian_media_articles?select=${colsArt}&relevance_status=eq.substantive&order=published_dt.desc&limit=${limit}`);
        items.push(...ind.map((r) => ({ ...r, _stream: "Indian Press" })));
      }
      if (stream === "live" || stream === "x") {
        const xp = await sbFetch(env, `x_posts?select=${colsX}&order=published_dt.desc&limit=${limit}`);
        items.push(...xp.map((r) => ({ ...r, _stream: "Social Media", title: r.text, source: r.author_name || r.handle, primary_section: r.structured_category })));
      }

      if (cat && cat !== "All") {
        items = items.filter((i) => (i.primary_section || "") === cat);
      }
      if (q) {
        items = items.filter((i) =>
          `${i.title || ""} ${i.headline_english || ""} ${i.summary || ""} ${i.source || ""}`.toLowerCase().includes(q)
        );
      }
      items.sort((a, b) => new Date(b.published_dt || 0) - new Date(a.published_dt || 0));
      return jsonRes({ items: items.slice(0, limit) });
    }

    if (path === "brief" && request.method === "POST") {
      const body = await request.json().catch(() => ({}));
      const title = String(body.title || "").trim();
      const summary = String(body.summary || "").trim();
      const source = String(body.source || "News").trim();
      const aiRes = await callAiWithFailover(env, [
        {
          role: "system",
          content:
            'You are a senior Nepal geopolitical news editor. Return ONLY valid JSON with keys "headline_english" (max 16 words) and "brief" (exact 2-sentence factual English summary, max 420 chars).',
        },
        { role: "user", content: `Outlet: ${source}\nHeadline: ${title}\nText: ${summary || title}` },
      ], 210, 0.1);
      if (!aiRes.ok) return jsonRes({ ok: false, error: aiRes.error }, 503);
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
        // use raw text
      }
      return jsonRes({ ok: true, headline_english: hl, brief: br, tier_badge: aiRes.tier_badge });
    }

    if (path === "qa" && request.method === "POST") {
      const body = await request.json().catch(() => ({}));
      const question = String(body.question || "").trim();
      if (!question) return jsonRes({ ok: false, error: "Empty question" }, 400);
      const np = await sbFetch(env, "articles?select=source,title,headline_english,primary_section&order=published_dt.desc&limit=10");
      const ctx = np.map((r, i) => `[${i + 1}] (${r.source} · ${r.primary_section}) ${r.headline_english || r.title}`).join("\n");
      const aiRes = await callAiWithFailover(env, [
        {
          role: "system",
          content: "You are the Nepal Intelligence Analyst. Answer concisely using ONLY the numbered evidence below and cite [1], [2].",
        },
        { role: "user", content: `Evidence:\n${ctx}\n\nQuestion: ${question}` },
      ], 360, 0.2);
      if (!aiRes.ok) return jsonRes({ ok: false, error: aiRes.error }, 503);
      return jsonRes({ ok: true, answer: aiRes.text, tier_badge: aiRes.tier_badge });
    }

    if (path === "health" && request.method === "GET") {
      const sh = await sbFetch(env, "source_health?select=source_name,status,last_discovery_time&order=source_name.asc&limit=40");
      return jsonRes({ ok: true, sources: sh });
    }

    return jsonRes({ error: "Not found" }, 404);
  } catch (err) {
    return jsonRes({ error: err.message || "Internal error" }, 500);
  }
}
