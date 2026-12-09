let currentStream = "live";
let currentItems = [];
let activeStoryId = "";

const $ = (id) => document.getElementById(id);

function esc(str) {
  return String(str || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  return { status: res.status, data: await res.json().catch(() => ({})) };
}

function clusterItems(items) {
  if (!$("cluster-chk").checked || currentStream !== "live") return items;
  const out = [];
  const leaders = [];
  for (const it of items) {
    if (it._stream === "Social Media") {
      out.push(it);
      continue;
    }
    const words = new Set(
      `${it.headline_english || ""} ${it.title || ""}`
        .toLowerCase()
        .split(/[\s,.:;!?'"()–-]+/)
        .filter((w) => w.length >= 4)
    );
    let matched = null;
    for (const [lead, lWords] of leaders) {
      if ((lead.source || "").toLowerCase() === (it.source || "").toLowerCase()) continue;
      let shared = 0;
      for (const w of words) if (lWords.has(w)) shared++;
      if (shared >= 3 && shared / Math.max(1, Math.min(words.size, lWords.size)) >= 0.35) {
        matched = lead;
        break;
      }
    }
    if (matched) {
      matched._cluster_count = (matched._cluster_count || 0) + 1;
      matched._cluster_sources = [...(matched._cluster_sources || []), it.source].filter(Boolean);
    } else {
      const copy = { ...it, _cluster_count: 0, _cluster_sources: [] };
      leaders.push([copy, words]);
      out.push(copy);
    }
  }
  return out;
}

async function init() {
  const savedTheme = localStorage.getItem("nsm_theme") || "light";
  document.documentElement.setAttribute("data-theme", savedTheme);
  const { data } = await api("/api/session");
  if (data.authenticated) showApp();
  else $("login-view").classList.remove("hidden");
}

function showApp() {
  $("login-view").classList.add("hidden");
  $("app-view").classList.remove("hidden");
  loadView();
}

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("login-err").classList.add("hidden");
  const { status, data } = await api("/api/login", {
    method: "POST",
    body: JSON.stringify({ username: $("login-user").value, password: $("login-pass").value }),
  });
  if (status === 200 && data.ok) showApp();
  else {
    $("login-err").textContent = data.error || "Invalid credentials";
    $("login-err").classList.remove("hidden");
  }
});

$("logout-btn").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST" });
  location.reload();
});

$("theme-btn").addEventListener("click", () => {
  const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", cur);
  localStorage.setItem("nsm_theme", cur);
});

$("nav-tabs").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-stream]");
  if (!btn) return;
  document.querySelectorAll("#nav-tabs .tab").forEach((t) => t.classList.remove("active"));
  btn.classList.add("active");
  currentStream = btn.dataset.stream;
  loadView();
});

["refresh-btn", "cat-select", "lang-select", "sort-select", "time-select", "cluster-chk"].forEach((id) => {
  $(id).addEventListener(id === "refresh-btn" ? "click" : "change", loadView);
});
$("search-input").addEventListener("keydown", (e) => { if (e.key === "Enter") loadView(); });
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    $("search-input").focus();
  }
});

async function loadView() {
  ["feed-list", "analysis-panel", "export-panel", "health-panel", "settings-panel"].forEach((id) => $(id).classList.add("hidden"));
  const isFeed = ["live", "nepali", "indian", "x"].includes(currentStream);
  $("toolbar").classList.toggle("hidden", !isFeed);
  const hours = $("time-select").value || "24";

  if (currentStream === "analysis") {
    $("analysis-panel").classList.remove("hidden");
    const { data } = await api(`/api/analytics?hours=${hours}`);
    if (data.ok) {
      $("ana-kpis").innerHTML = `
        <div class="card"><div class="sub">Nepali Portals</div><h2>${data.counts.nepali}</h2></div>
        <div class="card"><div class="sub">Indian Outlets</div><h2>${data.counts.indian}</h2></div>
        <div class="card"><div class="sub">Social Voices</div><h2>${data.counts.x}</h2></div>`;
      const maxC = Math.max(1, ...(data.categories || []).map((x) => x.count));
      $("ana-cats").innerHTML = (data.categories || [])
        .sort((a, b) => b.count - a.count)
        .map((x) => `<div class="bar-row"><span>${esc(x.category)}</span><div class="bar-track"><div class="bar-fill" style="width:${Math.round((x.count / maxC) * 100)}%"></div></div><b>${x.count}</b></div>`)
        .join("");
      const maxS = Math.max(1, ...(data.sentiments || []).map((x) => x.count));
      $("ana-sents").innerHTML = (data.sentiments || [])
        .sort((a, b) => b.count - a.count)
        .map((x) => `<div class="bar-row"><span>${esc(x.sentiment)}</span><div class="bar-track"><div class="bar-fill" style="width:${Math.round((x.count / maxS) * 100)}%"></div></div><b>${x.count}</b></div>`)
        .join("");
    }
    return;
  }

  if (currentStream === "export") {
    $("export-panel").classList.remove("hidden");
    return;
  }

  if (currentStream === "health") {
    $("health-panel").classList.remove("hidden");
    $("health-panel").innerHTML = "<p class='sub'>Loading portal health...</p>";
    const { data } = await api("/api/health");
    const all = [...(data.nepali || []), ...(data.indian || [])];
    $("health-panel").innerHTML = `<div class="health-grid">${all
      .map((s) => `<div class="card"><b>${esc(s.source_name)}</b><div class="sub">${esc(s.status || "operational")}</div></div>`)
      .join("")}</div>`;
    return;
  }

  if (currentStream === "settings") {
    $("settings-panel").classList.remove("hidden");
    const { data } = await api("/api/ntfy");
    if (data.config && data.config.ntfy_topic_url) $("ntfy-url").value = data.config.ntfy_topic_url;
    return;
  }

  $("feed-list").classList.remove("hidden");
  $("feed-list").innerHTML = "<p class='sub'>Loading stream...</p>";
  const q = encodeURIComponent($("search-input").value || "");
  const cat = encodeURIComponent($("cat-select").value || "All");
  const lang = encodeURIComponent($("lang-select").value || "All");
  const sort = $("sort-select").value || "newest";
  const { data } = await api(`/api/feeds?stream=${currentStream}&hours=${hours}&category=${cat}&language=${lang}&sort=${sort}&q=${q}&limit=60`);
  currentItems = clusterItems(data.items || []);
  if (!currentItems.length) {
    $("feed-list").innerHTML = "<div class='card'>No matching items found.</div>";
    return;
  }
  $("feed-list").innerHTML = currentItems
    .map((it, idx) => {
      const hasEn = it.headline_english && !/[\u0900-\u097f]/.test(it.headline_english);
      const mainTitle = hasEn ? it.headline_english : it.title;
      const nativeSub = hasEn && it.title !== it.headline_english ? `<div class="card-native">${esc(it.title)}</div>` : "";
      const clBadge = it._cluster_count > 0 ? `<span class="chip-cluster" title="${esc((it._cluster_sources || []).join(', '))}">+${it._cluster_count} outlets</span>` : "";
      return `
      <article class="card">
        <div class="card-meta">
          <span class="chip">${esc(it.primary_section || "General")}</span>
          ${clBadge}
          <b>${esc(it.source || "")}</b>
          <span>· ${esc(it._stream || "")}</span>
          <span>· ${it.published_dt ? new Date(it.published_dt).toLocaleString() : ""}</span>
        </div>
        <h3 class="card-title">${esc(mainTitle)}</h3>
        ${nativeSub}
        ${it.summary ? `<p class="card-sum">${esc(it.summary)}</p>` : ""}
        <div class="card-actions">
          <button class="btn-secondary" onclick="openBrief(${idx})">✨ Brief</button>
          <button class="btn-secondary" onclick="openRead(${idx})">📖 Read</button>
          ${it.link ? `<a class="btn-secondary" href="${esc(it.link)}" target="_blank" rel="noopener">Source ↗</a>` : ""}
        </div>
      </article>`;
    })
    .join("");
}

window.openBrief = async (idx) => {
  const it = currentItems[idx];
  if (!it) return;
  activeStoryId = it.canonical_id || it.id || "";
  $("brief-modal").classList.remove("hidden");
  $("brief-badge").textContent = "Generating brief...";
  $("brief-hl").textContent = it.headline_english || it.title || "";
  $("brief-body").textContent = "Contacting Tier 1 Local GPU / Tier 2 Cloudflare AI...";
  $("brief-src").href = it.link || "#";

  const { data } = await api("/api/brief", {
    method: "POST",
    body: JSON.stringify({ canonical_id: activeStoryId, title: it.title, summary: it.summary, source: it.source }),
  });
  if (data.ok) {
    $("brief-badge").textContent = data.tier_badge || "AI";
    $("brief-hl").textContent = data.headline_english || it.title;
    $("brief-body").textContent = data.brief || "";
    const waTxt = encodeURIComponent(`*${$("brief-hl").textContent}*\n\n${$("brief-body").textContent}\n\nSource: ${it.link || ""}`);
    $("brief-wa").href = `https://wa.me/?text=${waTxt}`;
  } else {
    $("brief-badge").textContent = "Unavailable";
    $("brief-body").textContent = data.error || "Could not generate brief.";
  }
};

window.openRead = async (idx) => {
  const it = currentItems[idx];
  if (!it) return;
  $("read-modal").classList.remove("hidden");
  $("read-badge").textContent = "Loading article...";
  $("read-hl").textContent = it.headline_english || it.title || "";
  $("read-body").textContent = "Fetching full text...";
  const { data } = await api("/api/read", {
    method: "POST",
    body: JSON.stringify({ canonical_id: it.canonical_id || "", stream: it._stream, title: it.title, summary: it.summary, translate: true }),
  });
  $("read-badge").textContent = data.tier_badge || "Original";
  $("read-body").textContent = data.translated_text || data.original_text || it.summary || "";
};

$("brief-close").addEventListener("click", () => $("brief-modal").classList.add("hidden"));
$("read-close").addEventListener("click", () => $("read-modal").classList.add("hidden"));
$("brief-link").addEventListener("click", async () => {
  await navigator.clipboard.writeText(`${location.origin}/?story=${encodeURIComponent(activeStoryId)}`);
  $("brief-link").textContent = "✓ Link Copied";
  setTimeout(() => ($("brief-link").textContent = "Copy Link"), 1500);
});
$("brief-copy").addEventListener("click", async () => {
  const txt = `*${$("brief-hl").textContent}*\n\n${$("brief-body").textContent}\n\nSource: ${$("brief-src").href}`;
  await navigator.clipboard.writeText(txt);
  $("brief-copy").textContent = "✓ Copied";
  setTimeout(() => ($("brief-copy").textContent = "Copy Brief"), 1500);
});

$("qa-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const q = $("qa-input").value.trim();
  if (!q) return;
  $("qa-input").value = "";
  $("qa-messages").innerHTML += `<div class="qa-msg"><b>You:</b> ${esc(q)}</div>`;
  const { data } = await api("/api/qa", { method: "POST", body: JSON.stringify({ question: q }) });
  const ans = data.ok ? `${data.answer}\n\n— ${data.tier_badge}` : data.error || "Error";
  $("qa-messages").innerHTML += `<div class="qa-msg"><b>Analyst AI:</b>\n${esc(ans)}</div>`;
  $("qa-messages").scrollTop = $("qa-messages").scrollHeight;
});

function downloadText(filename, text, mime) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: mime }));
  a.download = filename;
  a.click();
}
$("exp-csv").addEventListener("click", () => {
  const rows = ["Source,Category,Headline,Link", ...currentItems.map((i) => `"${(i.source || "").replace(/"/g, '""')}","${(i.primary_section || "").replace(/"/g, '""')}","${(i.headline_english || i.title || "").replace(/"/g, '""')}","${i.link || ""}"`)];
  downloadText("nepal_monitor.csv", rows.join("\n"), "text/csv");
});
$("exp-md").addEventListener("click", () => {
  const md = currentItems.map((i, n) => `${n + 1}. **${i.headline_english || i.title}** (${i.source} · ${i.primary_section})\n   ${i.link || ""}`).join("\n\n");
  downloadText("nepal_monitor.md", `# Nepal Media Briefing\n\n${md}`, "text/markdown");
});
$("exp-txt").addEventListener("click", () => {
  const txt = currentItems.map((i, n) => `${n + 1}. ${i.headline_english || i.title} (${i.source})\n${i.link || ""}`).join("\n\n");
  downloadText("nepal_monitor.txt", txt, "text/plain");
});

$("ntfy-test").addEventListener("click", async () => {
  const u = $("ntfy-url").value.trim();
  if (!u) return;
  const { data } = await api("/api/ntfy", { method: "POST", body: JSON.stringify({ test: true, ntfy_topic_url: u }) });
  $("ntfy-status").textContent = data.ok ? "✓ Test push sent to your phone." : "Failed to send test push.";
});

init();
