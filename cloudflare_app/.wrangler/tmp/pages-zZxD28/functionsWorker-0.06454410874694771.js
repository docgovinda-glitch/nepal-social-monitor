var __defProp = Object.defineProperty;
var __name = (target, value) => __defProp(target, "name", { value, configurable: true });

// api/[[route]].js
function jsonRes(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", ...headers }
  });
}
__name(jsonRes, "jsonRes");
async function sbFetch(env, path) {
  const base = (env.SUPABASE_URL || "").replace(/\/+$/, "");
  const key = env.SUPABASE_PUBLISHABLE_KEY || "";
  if (!base || !key) throw new Error("Supabase env vars not configured");
  const resp = await fetch(`${base}/rest/v1/${path}`, {
    headers: {
      apikey: key,
      Authorization: `Bearer ${key}`,
      "Content-Type": "application/json"
    }
  });
  if (!resp.ok) throw new Error(`Supabase HTTP ${resp.status}`);
  return resp.json();
}
__name(sbFetch, "sbFetch");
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
__name(signToken, "signToken");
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
__name(verifyToken, "verifyToken");
function getCookie(req, name) {
  const raw = req.headers.get("Cookie") || "";
  for (const part of raw.split(";")) {
    const [k, ...rest] = part.trim().split("=");
    if (k === name) return decodeURIComponent(rest.join("="));
  }
  return "";
}
__name(getCookie, "getCookie");
async function callAiWithFailover(env, messages, maxTokens = 220, temperature = 0.15) {
  const tunnelUrl = (env.LOCAL_AI_BASE_URL || "https://ai.gkshah.com.np/v1").replace(/\/+$/, "");
  const localKey = env.LOCAL_AI_API_KEY || "";
  try {
    const ctrl = new AbortController();
    const t = setTimeout(() => ctrl.abort(), 9e3);
    const r1 = await fetch(`${tunnelUrl}/chat/completions`, {
      method: "POST",
      signal: ctrl.signal,
      headers: {
        "Content-Type": "application/json",
        ...localKey ? { Authorization: `Bearer ${localKey}` } : {}
      },
      body: JSON.stringify({
        model: "local-gpu-model",
        messages,
        max_tokens: maxTokens,
        temperature,
        chat_template_kwargs: { enable_thinking: false },
        stream: false
      })
    });
    clearTimeout(t);
    if (r1.ok) {
      const d1 = await r1.json();
      const txt = (((d1.choices || [])[0] || {}).message || {}).content || "";
      if (txt.trim()) {
        return { ok: true, text: txt.trim(), tier_badge: "Tier 1 \xB7 Gemma 4 E2B \xB7 Local GPU" };
      }
    }
  } catch {
  }
  const acct = env.CLOUDFLARE_ACCOUNT_ID || "";
  const tok = env.CLOUDFLARE_AI_API_TOKEN || "";
  if (!acct || !tok) return { ok: false, error: "Tier 1 offline and Tier 2 Cloudflare AI not configured." };
  const models = [
    env.CLOUDFLARE_AI_MODEL || "@cf/google/gemma-4-26b-a4b-it",
    "@cf/qwen/qwen3-30b-a3b-fp8",
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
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
          stream: false
        })
      });
      if (r2.ok) {
        const d2 = await r2.json();
        const txt = (((d2.choices || [])[0] || {}).message || {}).content || "";
        if (txt.trim()) {
          const lbl = m.includes("gemma-4") ? "Gemma 4 26B" : m.includes("qwen3") ? "Qwen3 30B" : "Llama 3.3 70B";
          return { ok: true, text: txt.trim(), tier_badge: `Tier 2 \xB7 Cloudflare Workers AI (${lbl})` };
        }
      }
    } catch {
      continue;
    }
  }
  return { ok: false, error: "Both Tier 1 and Tier 2 AI engines are currently unavailable." };
}
__name(callAiWithFailover, "callAiWithFailover");
async function onRequest(context) {
  const { request, env } = context;
  const url = new URL(request.url);
  const path = url.pathname.replace(/^\/api\/?/, "");
  if (path === "session" && request.method === "GET") {
    const tok = getCookie(request, "nsm_cf_session");
    const sess2 = await verifyToken(env.APP_PASSWORD, tok);
    return jsonRes({ authenticated: Boolean(sess2), user: sess2 ? { username: sess2.u } : null });
  }
  if (path === "login" && request.method === "POST") {
    const body = await request.json().catch(() => ({}));
    const pwd = String(body.password || "");
    const uname = String(body.username || "admin").trim() || "admin";
    if (!env.APP_PASSWORD || pwd !== env.APP_PASSWORD) {
      return jsonRes({ ok: false, error: "Invalid password" }, 401);
    }
    const tok = await signToken(env.APP_PASSWORD, { u: uname, exp: Date.now() + 7 * 86400 * 1e3 });
    return jsonRes(
      { ok: true, user: { username: uname } },
      200,
      { "Set-Cookie": `nsm_cf_session=${encodeURIComponent(tok)}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=604800` }
    );
  }
  if (path === "logout" && request.method === "POST") {
    return jsonRes({ ok: true }, 200, {
      "Set-Cookie": "nsm_cf_session=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0"
    });
  }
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
        items = items.filter(
          (i) => `${i.title || ""} ${i.headline_english || ""} ${i.summary || ""} ${i.source || ""}`.toLowerCase().includes(q)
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
          content: 'You are a senior Nepal geopolitical news editor. Return ONLY valid JSON with keys "headline_english" (max 16 words) and "brief" (exact 2-sentence factual English summary, max 420 chars).'
        },
        { role: "user", content: `Outlet: ${source}
Headline: ${title}
Text: ${summary || title}` }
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
      }
      return jsonRes({ ok: true, headline_english: hl, brief: br, tier_badge: aiRes.tier_badge });
    }
    if (path === "qa" && request.method === "POST") {
      const body = await request.json().catch(() => ({}));
      const question = String(body.question || "").trim();
      if (!question) return jsonRes({ ok: false, error: "Empty question" }, 400);
      const np = await sbFetch(env, "articles?select=source,title,headline_english,primary_section&order=published_dt.desc&limit=10");
      const ctx = np.map((r, i) => `[${i + 1}] (${r.source} \xB7 ${r.primary_section}) ${r.headline_english || r.title}`).join("\n");
      const aiRes = await callAiWithFailover(env, [
        {
          role: "system",
          content: "You are the Nepal Intelligence Analyst. Answer concisely using ONLY the numbered evidence below and cite [1], [2]."
        },
        { role: "user", content: `Evidence:
${ctx}

Question: ${question}` }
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
__name(onRequest, "onRequest");

// ../.wrangler/tmp/pages-zZxD28/functionsRoutes-0.529081712480023.mjs
var routes = [
  {
    routePath: "/api/:route*",
    mountPath: "/api",
    method: "",
    middlewares: [],
    modules: [onRequest]
  }
];

// ../../../../../../.npm/_npx/32026684e21afda6/node_modules/path-to-regexp/dist.es2015/index.js
function lexer(str) {
  var tokens = [];
  var i = 0;
  while (i < str.length) {
    var char = str[i];
    if (char === "*" || char === "+" || char === "?") {
      tokens.push({ type: "MODIFIER", index: i, value: str[i++] });
      continue;
    }
    if (char === "\\") {
      tokens.push({ type: "ESCAPED_CHAR", index: i++, value: str[i++] });
      continue;
    }
    if (char === "{") {
      tokens.push({ type: "OPEN", index: i, value: str[i++] });
      continue;
    }
    if (char === "}") {
      tokens.push({ type: "CLOSE", index: i, value: str[i++] });
      continue;
    }
    if (char === ":") {
      var name = "";
      var j = i + 1;
      while (j < str.length) {
        var code = str.charCodeAt(j);
        if (
          // `0-9`
          code >= 48 && code <= 57 || // `A-Z`
          code >= 65 && code <= 90 || // `a-z`
          code >= 97 && code <= 122 || // `_`
          code === 95
        ) {
          name += str[j++];
          continue;
        }
        break;
      }
      if (!name)
        throw new TypeError("Missing parameter name at ".concat(i));
      tokens.push({ type: "NAME", index: i, value: name });
      i = j;
      continue;
    }
    if (char === "(") {
      var count = 1;
      var pattern = "";
      var j = i + 1;
      if (str[j] === "?") {
        throw new TypeError('Pattern cannot start with "?" at '.concat(j));
      }
      while (j < str.length) {
        if (str[j] === "\\") {
          pattern += str[j++] + str[j++];
          continue;
        }
        if (str[j] === ")") {
          count--;
          if (count === 0) {
            j++;
            break;
          }
        } else if (str[j] === "(") {
          count++;
          if (str[j + 1] !== "?") {
            throw new TypeError("Capturing groups are not allowed at ".concat(j));
          }
        }
        pattern += str[j++];
      }
      if (count)
        throw new TypeError("Unbalanced pattern at ".concat(i));
      if (!pattern)
        throw new TypeError("Missing pattern at ".concat(i));
      tokens.push({ type: "PATTERN", index: i, value: pattern });
      i = j;
      continue;
    }
    tokens.push({ type: "CHAR", index: i, value: str[i++] });
  }
  tokens.push({ type: "END", index: i, value: "" });
  return tokens;
}
__name(lexer, "lexer");
function parse(str, options) {
  if (options === void 0) {
    options = {};
  }
  var tokens = lexer(str);
  var _a = options.prefixes, prefixes = _a === void 0 ? "./" : _a, _b = options.delimiter, delimiter = _b === void 0 ? "/#?" : _b;
  var result = [];
  var key = 0;
  var i = 0;
  var path = "";
  var tryConsume = /* @__PURE__ */ __name(function(type) {
    if (i < tokens.length && tokens[i].type === type)
      return tokens[i++].value;
  }, "tryConsume");
  var mustConsume = /* @__PURE__ */ __name(function(type) {
    var value2 = tryConsume(type);
    if (value2 !== void 0)
      return value2;
    var _a2 = tokens[i], nextType = _a2.type, index = _a2.index;
    throw new TypeError("Unexpected ".concat(nextType, " at ").concat(index, ", expected ").concat(type));
  }, "mustConsume");
  var consumeText = /* @__PURE__ */ __name(function() {
    var result2 = "";
    var value2;
    while (value2 = tryConsume("CHAR") || tryConsume("ESCAPED_CHAR")) {
      result2 += value2;
    }
    return result2;
  }, "consumeText");
  var isSafe = /* @__PURE__ */ __name(function(value2) {
    for (var _i = 0, delimiter_1 = delimiter; _i < delimiter_1.length; _i++) {
      var char2 = delimiter_1[_i];
      if (value2.indexOf(char2) > -1)
        return true;
    }
    return false;
  }, "isSafe");
  var safePattern = /* @__PURE__ */ __name(function(prefix2) {
    var prev = result[result.length - 1];
    var prevText = prefix2 || (prev && typeof prev === "string" ? prev : "");
    if (prev && !prevText) {
      throw new TypeError('Must have text between two parameters, missing text after "'.concat(prev.name, '"'));
    }
    if (!prevText || isSafe(prevText))
      return "[^".concat(escapeString(delimiter), "]+?");
    return "(?:(?!".concat(escapeString(prevText), ")[^").concat(escapeString(delimiter), "])+?");
  }, "safePattern");
  while (i < tokens.length) {
    var char = tryConsume("CHAR");
    var name = tryConsume("NAME");
    var pattern = tryConsume("PATTERN");
    if (name || pattern) {
      var prefix = char || "";
      if (prefixes.indexOf(prefix) === -1) {
        path += prefix;
        prefix = "";
      }
      if (path) {
        result.push(path);
        path = "";
      }
      result.push({
        name: name || key++,
        prefix,
        suffix: "",
        pattern: pattern || safePattern(prefix),
        modifier: tryConsume("MODIFIER") || ""
      });
      continue;
    }
    var value = char || tryConsume("ESCAPED_CHAR");
    if (value) {
      path += value;
      continue;
    }
    if (path) {
      result.push(path);
      path = "";
    }
    var open = tryConsume("OPEN");
    if (open) {
      var prefix = consumeText();
      var name_1 = tryConsume("NAME") || "";
      var pattern_1 = tryConsume("PATTERN") || "";
      var suffix = consumeText();
      mustConsume("CLOSE");
      result.push({
        name: name_1 || (pattern_1 ? key++ : ""),
        pattern: name_1 && !pattern_1 ? safePattern(prefix) : pattern_1,
        prefix,
        suffix,
        modifier: tryConsume("MODIFIER") || ""
      });
      continue;
    }
    mustConsume("END");
  }
  return result;
}
__name(parse, "parse");
function match(str, options) {
  var keys = [];
  var re = pathToRegexp(str, keys, options);
  return regexpToFunction(re, keys, options);
}
__name(match, "match");
function regexpToFunction(re, keys, options) {
  if (options === void 0) {
    options = {};
  }
  var _a = options.decode, decode = _a === void 0 ? function(x) {
    return x;
  } : _a;
  return function(pathname) {
    var m = re.exec(pathname);
    if (!m)
      return false;
    var path = m[0], index = m.index;
    var params = /* @__PURE__ */ Object.create(null);
    var _loop_1 = /* @__PURE__ */ __name(function(i2) {
      if (m[i2] === void 0)
        return "continue";
      var key = keys[i2 - 1];
      if (key.modifier === "*" || key.modifier === "+") {
        params[key.name] = m[i2].split(key.prefix + key.suffix).map(function(value) {
          return decode(value, key);
        });
      } else {
        params[key.name] = decode(m[i2], key);
      }
    }, "_loop_1");
    for (var i = 1; i < m.length; i++) {
      _loop_1(i);
    }
    return { path, index, params };
  };
}
__name(regexpToFunction, "regexpToFunction");
function escapeString(str) {
  return str.replace(/([.+*?=^!:${}()[\]|/\\])/g, "\\$1");
}
__name(escapeString, "escapeString");
function flags(options) {
  return options && options.sensitive ? "" : "i";
}
__name(flags, "flags");
function regexpToRegexp(path, keys) {
  if (!keys)
    return path;
  var groupsRegex = /\((?:\?<(.*?)>)?(?!\?)/g;
  var index = 0;
  var execResult = groupsRegex.exec(path.source);
  while (execResult) {
    keys.push({
      // Use parenthesized substring match if available, index otherwise
      name: execResult[1] || index++,
      prefix: "",
      suffix: "",
      modifier: "",
      pattern: ""
    });
    execResult = groupsRegex.exec(path.source);
  }
  return path;
}
__name(regexpToRegexp, "regexpToRegexp");
function arrayToRegexp(paths, keys, options) {
  var parts = paths.map(function(path) {
    return pathToRegexp(path, keys, options).source;
  });
  return new RegExp("(?:".concat(parts.join("|"), ")"), flags(options));
}
__name(arrayToRegexp, "arrayToRegexp");
function stringToRegexp(path, keys, options) {
  return tokensToRegexp(parse(path, options), keys, options);
}
__name(stringToRegexp, "stringToRegexp");
function tokensToRegexp(tokens, keys, options) {
  if (options === void 0) {
    options = {};
  }
  var _a = options.strict, strict = _a === void 0 ? false : _a, _b = options.start, start = _b === void 0 ? true : _b, _c = options.end, end = _c === void 0 ? true : _c, _d = options.encode, encode = _d === void 0 ? function(x) {
    return x;
  } : _d, _e = options.delimiter, delimiter = _e === void 0 ? "/#?" : _e, _f = options.endsWith, endsWith = _f === void 0 ? "" : _f;
  var endsWithRe = "[".concat(escapeString(endsWith), "]|$");
  var delimiterRe = "[".concat(escapeString(delimiter), "]");
  var route = start ? "^" : "";
  for (var _i = 0, tokens_1 = tokens; _i < tokens_1.length; _i++) {
    var token = tokens_1[_i];
    if (typeof token === "string") {
      route += escapeString(encode(token));
    } else {
      var prefix = escapeString(encode(token.prefix));
      var suffix = escapeString(encode(token.suffix));
      if (token.pattern) {
        if (keys)
          keys.push(token);
        if (prefix || suffix) {
          if (token.modifier === "+" || token.modifier === "*") {
            var mod = token.modifier === "*" ? "?" : "";
            route += "(?:".concat(prefix, "((?:").concat(token.pattern, ")(?:").concat(suffix).concat(prefix, "(?:").concat(token.pattern, "))*)").concat(suffix, ")").concat(mod);
          } else {
            route += "(?:".concat(prefix, "(").concat(token.pattern, ")").concat(suffix, ")").concat(token.modifier);
          }
        } else {
          if (token.modifier === "+" || token.modifier === "*") {
            throw new TypeError('Can not repeat "'.concat(token.name, '" without a prefix and suffix'));
          }
          route += "(".concat(token.pattern, ")").concat(token.modifier);
        }
      } else {
        route += "(?:".concat(prefix).concat(suffix, ")").concat(token.modifier);
      }
    }
  }
  if (end) {
    if (!strict)
      route += "".concat(delimiterRe, "?");
    route += !options.endsWith ? "$" : "(?=".concat(endsWithRe, ")");
  } else {
    var endToken = tokens[tokens.length - 1];
    var isEndDelimited = typeof endToken === "string" ? delimiterRe.indexOf(endToken[endToken.length - 1]) > -1 : endToken === void 0;
    if (!strict) {
      route += "(?:".concat(delimiterRe, "(?=").concat(endsWithRe, "))?");
    }
    if (!isEndDelimited) {
      route += "(?=".concat(delimiterRe, "|").concat(endsWithRe, ")");
    }
  }
  return new RegExp(route, flags(options));
}
__name(tokensToRegexp, "tokensToRegexp");
function pathToRegexp(path, keys, options) {
  if (path instanceof RegExp)
    return regexpToRegexp(path, keys);
  if (Array.isArray(path))
    return arrayToRegexp(path, keys, options);
  return stringToRegexp(path, keys, options);
}
__name(pathToRegexp, "pathToRegexp");

// ../../../../../../.npm/_npx/32026684e21afda6/node_modules/wrangler/templates/pages-template-worker.ts
var escapeRegex = /[.+?^${}()|[\]\\]/g;
function getOriginalPathPrefix(requestPath, normalizedPrefix) {
  let end = 0;
  for (let index = 0; index < normalizedPrefix.length; index++) {
    end++;
    if (normalizedPrefix[index] === "/") {
      while (requestPath[end] === "/") {
        end++;
      }
    }
  }
  return requestPath.slice(0, end);
}
__name(getOriginalPathPrefix, "getOriginalPathPrefix");
function* executeRequest(request) {
  const requestPath = new URL(request.url).pathname;
  const normalizedRequestPath = requestPath.replace(/\/+/g, "/");
  for (const route of [...routes].reverse()) {
    if (route.method && route.method !== request.method) {
      continue;
    }
    const routeMatcher = match(route.routePath.replace(escapeRegex, "\\$&"), {
      end: false
    });
    const mountMatcher = match(route.mountPath.replace(escapeRegex, "\\$&"), {
      end: false
    });
    const matchResult = routeMatcher(requestPath) || routeMatcher(normalizedRequestPath);
    const originalMountMatch = mountMatcher(requestPath);
    const mountMatchResult = originalMountMatch || mountMatcher(normalizedRequestPath);
    if (matchResult && mountMatchResult) {
      const path = originalMountMatch ? originalMountMatch.path : getOriginalPathPrefix(requestPath, mountMatchResult.path);
      for (const handler of route.middlewares.flat()) {
        yield {
          handler,
          params: matchResult.params,
          path
        };
      }
    }
  }
  for (const route of routes) {
    if (route.method && route.method !== request.method) {
      continue;
    }
    const routeMatcher = match(route.routePath.replace(escapeRegex, "\\$&"), {
      end: true
    });
    const mountMatcher = match(route.mountPath.replace(escapeRegex, "\\$&"), {
      end: false
    });
    const matchResult = routeMatcher(requestPath);
    const mountMatchResult = mountMatcher(requestPath);
    if (matchResult && mountMatchResult && route.modules.length) {
      for (const handler of route.modules.flat()) {
        yield {
          handler,
          params: matchResult.params,
          path: matchResult.path
        };
      }
      break;
    }
  }
}
__name(executeRequest, "executeRequest");
var pages_template_worker_default = {
  async fetch(originalRequest, env, workerContext) {
    let request = originalRequest;
    const handlerIterator = executeRequest(request);
    let data = {};
    let isFailOpen = false;
    const next = /* @__PURE__ */ __name(async (input, init) => {
      if (input !== void 0) {
        let url = input;
        if (typeof input === "string") {
          url = new URL(input, request.url).toString();
        }
        request = new Request(url, init);
      }
      const result = handlerIterator.next();
      if (result.done === false) {
        const { handler, params, path } = result.value;
        const context = {
          request: new Request(request.clone()),
          functionPath: path,
          next,
          params,
          get data() {
            return data;
          },
          set data(value) {
            if (typeof value !== "object" || value === null) {
              throw new Error("context.data must be an object");
            }
            data = value;
          },
          env,
          waitUntil: workerContext.waitUntil.bind(workerContext),
          passThroughOnException: /* @__PURE__ */ __name(() => {
            isFailOpen = true;
          }, "passThroughOnException")
        };
        const response = await handler(context);
        if (!(response instanceof Response)) {
          throw new Error("Your Pages function should return a Response");
        }
        return cloneResponse(response);
      } else if ("ASSETS") {
        const response = await env["ASSETS"].fetch(request);
        return cloneResponse(response);
      } else {
        const response = await fetch(request);
        return cloneResponse(response);
      }
    }, "next");
    try {
      return await next();
    } catch (error) {
      if (isFailOpen) {
        const response = await env["ASSETS"].fetch(request);
        return cloneResponse(response);
      }
      throw error;
    }
  }
};
var cloneResponse = /* @__PURE__ */ __name((response) => (
  // https://fetch.spec.whatwg.org/#null-body-status
  new Response(
    [101, 204, 205, 304].includes(response.status) ? null : response.body,
    response
  )
), "cloneResponse");
export {
  pages_template_worker_default as default
};
