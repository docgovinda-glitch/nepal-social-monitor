let currentStream = "live";
let currentItems = [];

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

async function init() {
  const savedTheme = localStorage.getItem("nsm_theme") || "light";
  document.documentElement.setAttribute("data-theme", savedTheme);

  const { data } = await api("/api/session");
  if (data.authenticated) {
    showApp();
  } else {
    $("login-view").classList.remove("hidden");
  }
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
  if (status === 200 && data.ok) {
    showApp();
  } else {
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

$("refresh-btn").addEventListener("click", loadView);
$("cat-select").addEventListener("change", loadView);
$("search-input").addEventListener("keydown", (e) => { if (e.key === "Enter") loadView(); });

async function loadView() {
  $("feed-list").classList.add("hidden");
  $("qa-panel").classList.add("hidden");
  $("health-panel").classList.add("hidden");
  $("toolbar").classList.toggle("hidden", currentStream === "qa" || currentStream === "health");

  if (currentStream === "qa") {
    $("qa-panel").classList.remove("hidden");
    return;
  }
  if (currentStream === "health") {
    $("health-panel").classList.remove("hidden");
    $("health-panel").innerHTML = "<p class='sub'>Loading portal health...</p>";
    const { data } = await api("/api/health");
    const list = data.sources || [];
    $("health-panel").innerHTML = `<div class="health-grid">${list
      .map((s) => `<div class="card"><b>${esc(s.source_name)}</b><div class="sub">${esc(s.status || "operational")}</div></div>`)
      .join("")}</div>`;
    return;
  }

  $("feed-list").classList.remove("hidden");
  $("feed-list").innerHTML = "<p class='sub'>Loading stream...</p>";
  const q = encodeURIComponent($("search-input").value || "");
  const cat = encodeURIComponent($("cat-select").value || "All");
  const { data } = await api(`/api/feeds?stream=${currentStream}&category=${cat}&q=${q}&limit=40`);
  currentItems = data.items || [];
  if (!currentItems.length) {
    $("feed-list").innerHTML = "<div class='card'>No matching items found.</div>";
    return;
  }
  $("feed-list").innerHTML = currentItems
    .map((it, idx) => {
      const hasEn = it.headline_english && !/[\u0900-\u097f]/.test(it.headline_english);
      const mainTitle = hasEn ? it.headline_english : it.title;
      const nativeSub = hasEn && it.title !== it.headline_english ? `<div class="card-native">${esc(it.title)}</div>` : "";
      return `
      <article class="card">
        <div class="card-meta">
          <span class="chip">${esc(it.primary_section || "General")}</span>
          <b>${esc(it.source || "")}</b>
          <span>· ${esc(it._stream || "")}</span>
          <span>· ${it.published_dt ? new Date(it.published_dt).toLocaleString() : ""}</span>
        </div>
        <h3 class="card-title">${esc(mainTitle)}</h3>
        ${nativeSub}
        ${it.summary ? `<p class="card-sum">${esc(it.summary)}</p>` : ""}
        <div class="card-actions">
          <button class="btn-secondary" onclick="openBrief(${idx})">✨ Brief</button>
          ${it.link ? `<a class="btn-secondary" href="${esc(it.link)}" target="_blank" rel="noopener">Read ↗</a>` : ""}
        </div>
      </article>`;
    })
    .join("");
}

window.openBrief = async (idx) => {
  const it = currentItems[idx];
  if (!it) return;
  $("brief-modal").classList.remove("hidden");
  $("brief-badge").textContent = "Generating brief...";
  $("brief-hl").textContent = it.headline_english || it.title || "";
  $("brief-body").textContent = "Contacting Tier 1 Local GPU / Tier 2 Cloudflare AI...";
  $("brief-src").href = it.link || "#";

  const { data } = await api("/api/brief", {
    method: "POST",
    body: JSON.stringify({ title: it.title, summary: it.summary, source: it.source }),
  });
  if (data.ok) {
    $("brief-badge").textContent = data.tier_badge || "AI";
    $("brief-hl").textContent = data.headline_english || it.title;
    $("brief-body").textContent = data.brief || "";
  } else {
    $("brief-badge").textContent = "Unavailable";
    $("brief-body").textContent = data.error || "Could not generate brief.";
  }
};

$("brief-close").addEventListener("click", () => $("brief-modal").classList.add("hidden"));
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

init();
