const state = {
  token: localStorage.getItem("gs_token") || "",
  page: "dashboard",
  accountsPage: 1,
  accountsTotal: 0,
  pageSize: 20,
  initialized: null, // null unknown, true/false
};

const $ = (id) => document.getElementById(id);

// New API–style theme (light/dark/system) + language
if (typeof window.gsInitThemeLang === "function") {
  window.gsInitThemeLang();
}

function toast(msg, type = "") {
  const el = $("toast");
  el.textContent = msg;
  el.className = `toast ${type}`;
  setTimeout(() => el.classList.add("hidden"), 2800);
}

function t(key) {
  return typeof window.gsT === "function" ? window.gsT(key) : key;
}

/** New API–style scroll-triggered landing animations */
let _animObserver = null;
function initScrollAnimations(root) {
  const scope = root || document;
  const nodes = scope.querySelectorAll("[data-animate], [data-animate-stagger]");
  if (!nodes.length) return;
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    nodes.forEach((el) => el.classList.add("in-view"));
    return;
  }
  if (_animObserver) _animObserver.disconnect();
  _animObserver = new IntersectionObserver(
    (entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add("in-view");
          _animObserver.unobserve(entry.target);
        }
      });
    },
    { threshold: 0.12, rootMargin: "0px 0px -8% 0px" }
  );
  nodes.forEach((el) => {
    // re-trigger when revisiting home
    el.classList.remove("in-view");
    // hero children already CSS-animated; keep observer for below-fold
    if (el.closest(".hero") && !el.hasAttribute("data-animate") && !el.hasAttribute("data-animate-stagger")) {
      return;
    }
    _animObserver.observe(el);
  });
}

function escapeHtml(s) {
  return String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (!(opts.body instanceof FormData)) {
    headers["Content-Type"] = headers["Content-Type"] || "application/json";
  }
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  const res = await fetch(path, { ...opts, headers });
  if (
    res.status === 401 &&
    path.startsWith("/api/") &&
    !path.includes("/auth/login") &&
    !path.includes("/public/") &&
    !path.includes("/setup/")
  ) {
    logout(false);
    location.hash = "#/login";
    throw new Error(t("Session expired"));
  }
  if (res.status === 403 && path.includes("/auth/login")) {
    const data = await res.json().catch(() => ({}));
    const err = new Error(data.detail || t("Setup required"));
    err.code = 403;
    throw err;
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || data.message || `HTTP ${res.status}`);
  return data;
}

async function ensureSetupStatus() {
  if (state.initialized !== null) return state.initialized;
  try {
    const s = await api("/api/setup/status");
    state.initialized = !!s.initialized;
  } catch {
    state.initialized = true;
  }
  return state.initialized;
}

function setPublicHeaderVisible(show) {
  const h = $("pub-header");
  if (h) h.classList.toggle("hidden", !show);
}

function showView(name) {
  ["home", "docs", "status", "pricing", "login", "setup", "console"].forEach((v) => {
    const el = $(`view-${v}`);
    if (el) el.classList.toggle("hidden", v !== name);
  });
  setPublicHeaderVisible(name !== "console" && name !== "login" && name !== "setup");
  document.querySelectorAll(".pub-links a[data-nav]").forEach((a) => {
    const nav = a.getAttribute("data-nav");
    a.classList.toggle("active", nav === name);
  });
  if (typeof window.gsApplyI18n === "function") window.gsApplyI18n();
  if (state.token) {
    const btn = $("nav-console-btn");
    if (btn) btn.textContent = t("Console");
  }
  if (name === "home") {
    // next frame so CSS initial opacity:0 is applied before observer
    requestAnimationFrame(() => initScrollAnimations($("view-home")));
  }
}

function logout(redirect = true) {
  state.token = "";
  localStorage.removeItem("gs_token");
  if (redirect) location.hash = state.initialized === false ? "#/setup" : "#/login";
}

async function doLogin() {
  $("login-error").textContent = "";
  const hint = $("login-setup-hint");
  if (hint) hint.style.display = "none";
  try {
    const data = await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({
        username: $("login-user").value.trim(),
        password: $("login-pass").value,
      }),
    });
    state.token = data.token;
    state.initialized = true;
    localStorage.setItem("gs_token", state.token);
    toast(t("Login success"), "ok");
    location.hash = "#/console";
  } catch (e) {
    $("login-error").textContent = e.message || String(e);
    if ((String(e.message || "").includes("未初始化") || String(e.message || "").toLowerCase().includes("setup")) && hint) {
      hint.style.display = "block";
    }
  }
}

async function doSetup() {
  $("setup-error").textContent = "";
  try {
    const body = {
      site_name: $("setup-site").value.trim() || "Grok Scheduler",
      username: $("setup-user").value.trim(),
      password: $("setup-pass").value,
      confirm_password: $("setup-pass2").value,
      g2a_base_url: $("setup-g2a-base").value.trim(),
      g2a_admin_user: $("setup-g2a-user").value.trim() || "admin",
      g2a_admin_pass: $("setup-g2a-pass").value,
      g2a_target: $("setup-g2a-target").value || "build",
      auto_refill_enabled: $("setup-auto").checked,
      auto_refill_min: Number($("setup-min").value || 5),
      auto_refill_batch: Number($("setup-batch").value || 3),
      auto_refill_interval_sec: 60,
      proxy: "",
    };
    const data = await api("/api/setup/init", {
      method: "POST",
      body: JSON.stringify(body),
    });
    state.token = data.token;
    state.initialized = true;
    localStorage.setItem("gs_token", state.token);
    toast(t("Setup success"), "ok");
    location.hash = "#/console";
  } catch (e) {
    $("setup-error").textContent = e.message || String(e);
  }
}

function switchConsolePage(name) {
  state.page = name;
  // drill-in: settings opens nested sidebar view
  const prev = state._sidebarView || "root";
  const next = name === "settings" ? "settings" : "root";
  if (prev !== next) setSidebarView(next, next === "settings" ? "in" : "out");
  state._sidebarView = next;

  document.querySelectorAll(".app-sidebar .nav-item[data-page], .top-nav-link[data-page]").forEach((el) => {
    el.classList.toggle("active", el.dataset.page === name);
  });
  document.querySelectorAll("#view-console .page").forEach((el) => el.classList.add("hidden"));
  const page = $(`page-${name}`);
  if (page) page.classList.remove("hidden");
  const pad = $("main-pad");
  if (pad) {
    pad.classList.remove("page-enter");
    void pad.offsetWidth;
    pad.classList.add("page-enter");
  }
  const meta = {
    dashboard: [t("Dashboard"), t("m1_desc")],
    accounts: [t("Stock"), t("f1_desc")],
    import: [t("Import"), t("how2_desc")],
    events: [t("Events"), t("m2_desc")],
    settings: [t("Settings"), t("how1_desc")],
    about: [t("About"), t("footer_tagline")],
  }[name] || [name, ""];
  $("page-title").textContent = meta[0];
  $("page-desc").textContent = meta[1];
  if (typeof window.gsApplyI18n === "function") window.gsApplyI18n();
  if (name === "dashboard") loadDashboard();
  if (name === "accounts") loadAccounts();
  if (name === "settings") loadSettings();
  if (name === "events") loadEventsFull();
}

async function loadHomeStats() {
  try {
    const data = await api("/api/public/status");
    state.initialized = data.initialized !== false && !data.need_setup;
    $("home-total").textContent = data.stock?.total ?? 0;
    $("home-ready").textContent = data.stock?.ready ?? 0;
    $("home-g2a").textContent = data.g2a?.ok ? data.g2a.count ?? 0 : "-";
    $("home-svc").textContent = data.ok ? t("OK") : t("Down");
    $("home-svc").style.color = data.ok ? "var(--success)" : "var(--destructive)";
    $("home-hint").textContent = data.need_setup
      ? t("Setup required")
      : data.g2a?.ok
        ? `G2A ${data.g2a.provider || "-"} · min ${data.g2a.min ?? "-"}`
        : data.g2a?.error || t("G2A not configured");
  } catch (e) {
    $("home-svc").textContent = t("Down");
    $("home-hint").textContent = e.message || "error";
  }
}

async function loadStatusPage() {
  try {
    const data = await api("/api/public/status");
    state.initialized = data.initialized !== false && !data.need_setup;
    $("status-cards").innerHTML = `
      <div class="stat-item"><div class="num" style="color:var(--success)">OK</div><div class="lbl">${t("Service Status")} · ${escapeHtml(data.time || "")}</div></div>
      <div class="stat-item"><div class="num">${data.stock?.total ?? 0}</div><div class="lbl">${t("Local Stock")} · ready ${data.stock?.ready ?? 0}</div></div>
      <div class="stat-item"><div class="num" style="color:${data.g2a?.ok ? "var(--success)" : "var(--warning)"}">${data.g2a?.ok ? t("Online") : t("Offline")}</div><div class="lbl">${escapeHtml(data.g2a?.provider || data.g2a?.error || "")}</div></div>
      <div class="stat-item"><div class="num">${data.need_setup ? t("Setup required") : data.g2a?.ok ? data.g2a.count ?? 0 : "-"}</div><div class="lbl">${data.need_setup ? t("complete setup") : t("G2A Pool") + " · " + t("Min") + " " + (data.g2a?.min ?? "-")}</div></div>
    `;
    $("status-json").textContent = JSON.stringify(data, null, 2);
  } catch (e) {
    $("status-cards").innerHTML = `<div class="card"><p class="error">${escapeHtml(e.message)}</p></div>`;
    $("status-json").textContent = String(e);
  }
}

function formatEventMessage(e) {
  const code = e.code || "";
  const p = e.params || {};
  if (code && typeof window.gsT === "function") {
    // prefer structured i18n templates: evt_xxx with {key} placeholders
    let tpl = t(code);
    if (tpl && tpl !== code) {
      return String(tpl).replace(/\{(\w+)\}/g, (_, k) =>
        p[k] !== undefined && p[k] !== null ? String(p[k]) : ""
      );
    }
  }
  // legacy plain message fallback
  return e.message || code || "";
}

function levelLabel(level) {
  const map = { info: t("lvl_info"), warn: t("lvl_warn"), error: t("lvl_error") };
  return map[level] || level || "info";
}

function renderG2AStatus(g) {
  const badge = $("g2a-badge");
  const set = (id, v) => {
    const el = $(id);
    if (el) el.textContent = v;
  };
  if (g.ok) {
    const autoOn = g.auto_enabled === true || g.auto === true || g.auto === "true" || g.auto === "1";
    badge.textContent = t("Online");
    badge.className = "badge ok";
    $("stat-g2a").textContent = g.count ?? 0;
    $("stat-g2a-hint").textContent = `${t("Min")} ${g.min ?? "-"} · ${t("Auto Refill")} ${autoOn ? t("On") : t("Off")}`;
    set("g2a-conn", t("g2a_conn_ok"));
    set("g2a-pool", `${g.count ?? 0} / ${t("Min")} ${g.min ?? "-"}`);
    set("g2a-target", (g.target || g.provider || "build").replace("grok_", "").toUpperCase());
    set("g2a-auto", autoOn ? `${t("On")} · ${t("Min")} ${g.min ?? "-"}` : t("Off"));
    set("g2a-url", g.base_url || "—");
    set(
      "g2a-hint",
      autoOn
        ? t("g2a_hint_auto").replace("{min}", String(g.min ?? "-")).replace("{count}", String(g.count ?? 0))
        : t("g2a_hint_manual").replace("{count}", String(g.count ?? 0))
    );
  } else if (g.configured) {
    badge.textContent = t("Offline");
    badge.className = "badge bad";
    $("stat-g2a").textContent = "-";
    $("stat-g2a-hint").textContent = g.error || t("G2A not configured");
    set("g2a-conn", t("g2a_conn_fail"));
    set("g2a-pool", "—");
    set("g2a-target", "—");
    set("g2a-auto", "—");
    set("g2a-url", "—");
    set("g2a-hint", g.error || t("g2a_hint_error"));
  } else {
    badge.textContent = t("Unset");
    badge.className = "badge warn";
    $("stat-g2a").textContent = "-";
    $("stat-g2a-hint").textContent = t("G2A not configured");
    set("g2a-conn", t("Unset"));
    set("g2a-pool", "—");
    set("g2a-target", "—");
    set("g2a-auto", "—");
    set("g2a-url", "—");
    set("g2a-hint", t("g2a_hint_unset"));
  }
}

async function loadDashboard() {
  try {
    const data = await api("/api/dashboard");
    $("stat-total").textContent = data.stock.total;
    $("stat-ready").textContent = data.stock.ready;
    $("stat-pushed").textContent = data.stock.pushed;
    $("stat-failed").textContent = data.stock.failed ?? 0;
    renderG2AStatus(data.g2a || {});
    renderEvents($("event-list"), data.events || []);
  } catch (e) {
    toast(e.message, "error");
  }
}

function renderEvents(el, events) {
  el.innerHTML =
    (events || [])
      .map(
        (e) => `<div class="event-item">
        <div class="lvl ${escapeHtml(e.level || "info")}">${escapeHtml(levelLabel(e.level || "info"))}</div>
        <div><div>${escapeHtml(formatEventMessage(e))}</div><div class="muted">${escapeHtml(e.created_at || "")}</div></div>
      </div>`
      )
      .join("") || `<div class="muted">${t("No events")}</div>`;
}

async function loadEventsFull() {
  try {
    const data = await api("/api/dashboard");
    renderEvents($("events-full"), data.events || []);
  } catch (e) {
    toast(e.message, "error");
  }
}

async function loadAccounts() {
  try {
    const status = $("filter-status").value;
    const q = $("filter-q").value.trim();
    const params = new URLSearchParams({
      page: String(state.accountsPage),
      page_size: String(state.pageSize),
    });
    if (status) params.set("status", status);
    if (q) params.set("q", q);
    const data = await api(`/api/accounts?${params}`);
    state.accountsTotal = data.total;
    const pages = Math.max(1, Math.ceil(data.total / state.pageSize));
    $("page-info").textContent = `${data.page} / ${pages} · ${t("Total")} ${data.total}`;
    $("account-tbody").innerHTML =
      (data.items || [])
        .map((a) => {
          const st = normalizeStatus(a.status);
          const reason = probeReason(a.probe_detail, a.last_error);
          return `<tr data-id="${a.id}">
        <td><input type="checkbox" class="acc-check" data-id="${a.id}" /></td>
        <td>${a.id}</td>
        <td>${escapeHtml(a.email || "")}</td>
        <td><span class="badge ${st}">${escapeHtml(statusLabel(st))}</span></td>
        <td>${a.has_oauth ? "有" : "无"}</td>
        <td class="muted" title="${escapeHtml(a.probe_detail || a.last_error || "")}">${escapeHtml(reason)}</td>
        <td>${escapeHtml(a.source || "")}</td>
        <td>${escapeHtml(String(a.updated_at || "").replace("T", " ").replace("Z", ""))}</td>
        <td class="row-actions-cell">
          <button class="btn btn-blue btn-sm" data-act="probe" data-id="${a.id}">测活</button>
          <button class="btn btn-outline btn-sm" data-act="dl" data-id="${a.id}" ${a.has_oauth ? "" : "disabled"}>下载</button>
          <button class="btn btn-outline btn-sm" data-act="push" data-id="${a.id}" ${st === "ready" ? "" : "disabled"}>推送</button>
          <button class="btn btn-outline btn-sm" data-act="reset" data-id="${a.id}" ${st === "wait_reset" ? "" : "disabled"}>重置</button>
          <button class="btn btn-outline btn-sm btn-danger" data-act="del" data-id="${a.id}">删除</button>
        </td>
      </tr>`;
        })
        .join("") || `<tr><td colspan="9" class="muted">暂无数据</td></tr>`;
    bindAccountRowActions();
    const chkAll = $("chk-all");
    if (chkAll) chkAll.checked = false;
    updateSelectionUI();
  } catch (e) {
    toast(e.message, "error");
  }
}

/** 测活相关只认三种：可用 / 等待重置 / 失效；pushed 单独保留 */
function normalizeStatus(s) {
  const v = String(s || "");
  if (v === "ready" || v === "wait_reset" || v === "unusable" || v === "pushed") return v;
  if (v === "failed") return "wait_reset";
  return v || "wait_reset";
}

function statusLabel(s) {
  const m = {
    ready: "可用",
    wait_reset: "等待重置",
    unusable: "失效",
    pushed: "已推送",
  };
  return m[normalizeStatus(s)] || s || "-";
}

function probeReason(detail, lastError) {
  let s = String(detail || lastError || "").trim();
  // 去掉前缀「可用 · / 等待重置 · / 失效 ·」
  s = s.replace(/^(可用|等待重置|失效)\s*[·•]\s*/, "");
  // 过长 JSON 错误只留 code
  try {
    if (s.startsWith("{")) {
      const j = JSON.parse(s);
      s = j.code || j.error || s;
    }
  } catch (_) {}
  if (s.length > 48) s = s.slice(0, 48) + "…";
  return s || "-";
}

function selectedIds() {
  return Array.from(document.querySelectorAll("#account-tbody .acc-check:checked"))
    .map((el) => Number(el.getAttribute("data-id")))
    .filter((n) => n > 0);
}

function updateSelectionUI() {
  const ids = selectedIds();
  const n = ids.length;
  const sel = $("sel-count");
  if (sel) sel.textContent = `已选 ${n}`;
  ["btn-bulk-probe", "btn-bulk-dl", "btn-bulk-push", "btn-bulk-reset", "btn-bulk-del"].forEach((id) => {
    const b = $(id);
    if (b) b.disabled = n === 0;
  });
  document.querySelectorAll("#account-tbody tr[data-id]").forEach((tr) => {
    const c = tr.querySelector(".acc-check");
    tr.classList.toggle("row-selected", !!(c && c.checked));
  });
  const all = Array.from(document.querySelectorAll("#account-tbody .acc-check"));
  const chkAll = $("chk-all");
  if (chkAll) {
    chkAll.checked = all.length > 0 && all.every((c) => c.checked);
    chkAll.indeterminate = all.some((c) => c.checked) && !chkAll.checked;
  }
}

function bindAccountRowActions() {
  const tb = $("account-tbody");
  if (!tb || tb._boundActs) return;
  tb._boundActs = true;
  tb.addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-act]");
    if (!btn || btn.disabled) return;
    const id = Number(btn.getAttribute("data-id"));
    const act = btn.getAttribute("data-act");
    if (!id) return;
    if (act === "probe") probeOne(id, btn);
    else if (act === "dl") downloadG2a(id);
    else if (act === "push") pushOne(id);
    else if (act === "reset") resetOne(id);
    else if (act === "del") delOne(id);
  });
  tb.addEventListener("change", (ev) => {
    if (ev.target && ev.target.classList && ev.target.classList.contains("acc-check")) {
      updateSelectionUI();
    }
  });
}

async function probeOne(id, btn) {
  try {
    if (btn) {
      btn.disabled = true;
      btn.textContent = "…";
    }
    const r = await api(`/api/accounts/${id}/probe`, { method: "POST" });
    const label = r.label || statusLabel(r.verdict) || "?";
    toast(`#${id} 测活 → ${label}`, r.verdict === "ready" ? "ok" : "error");
    loadAccounts();
  } catch (e) {
    toast(e.message, "error");
    if (btn) {
      btn.disabled = false;
      btn.textContent = "测活";
    }
  }
}

async function bulkProbe() {
  const ids = selectedIds();
  if (!ids.length) return toast("请先勾选账号", "error");
  const btn = $("btn-bulk-probe");
  try {
    if (btn) {
      btn.disabled = true;
      btn.textContent = `测活中 ${ids.length}…`;
    }
    const r = await api("/api/accounts/probe", {
      method: "POST",
      body: JSON.stringify({ ids }),
    });
    toast(
      `批量测活：可用 ${r.ready} · 等待重置 ${r.wait_reset} · 失效 ${r.unusable}`,
      r.ready && !r.unusable ? "ok" : "error"
    );
    loadAccounts();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "批量测活";
    }
  }
}

async function downloadG2a(id) {
  try {
    const headers = {};
    if (state.token) headers.Authorization = `Bearer ${state.token}`;
    const res = await fetch(`/api/accounts/${id}/g2a.json`, { headers });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        msg = j.detail || j.error || msg;
      } catch (_) {}
      throw new Error(msg);
    }
    const text = await res.text();
    let email = `id${id}`;
    try {
      const j = JSON.parse(text);
      if (j.email) email = j.email;
    } catch (_) {}
    const blob = new Blob([text], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const safe = String(email).replace(/@/g, "_").replace(/[^\w.\-]+/g, "_");
    a.href = url;
    a.download = `xai-${safe}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    toast(t("Downloaded"), "ok");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function bulkDownload() {
  const ids = selectedIds();
  if (!ids.length) return toast("请先勾选账号", "error");
  const btn = $("btn-bulk-dl");
  try {
    if (btn) {
      btn.disabled = true;
      btn.textContent = "打包中…";
    }
    const headers = { "Content-Type": "application/json" };
    if (state.token) headers.Authorization = `Bearer ${state.token}`;
    const res = await fetch("/api/accounts/g2a-bundle", {
      method: "POST",
      headers,
      body: JSON.stringify({ ids }),
    });
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        msg = j.detail || j.error || msg;
      } catch (_) {}
      throw new Error(msg);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `g2a-bundle-${ids.length}.zip`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    const packed = res.headers.get("X-Packed-Count") || ids.length;
    toast(`已下载 ZIP（${packed} 个凭证）`, "ok");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "批量下载";
    }
    updateSelectionUI();
  }
}

async function pushOne(id) {
  try {
    const r = await api("/api/accounts/push", {
      method: "POST",
      body: JSON.stringify({ ids: [id] }),
    });
    toast(`${t("Push done")} ok=${r.pushed} fail=${r.failed}`, r.failed ? "error" : "ok");
    loadAccounts();
  } catch (e) {
    toast(e.message, "error");
  }
}

async function bulkPush() {
  const ids = selectedIds();
  if (!ids.length) return toast("请先勾选账号", "error");
  if (!confirm(`确认推送选中的 ${ids.length} 个账号？`)) return;
  const btn = $("btn-bulk-push");
  try {
    if (btn) {
      btn.disabled = true;
      btn.textContent = "推送中…";
    }
    const r = await api("/api/accounts/push", {
      method: "POST",
      body: JSON.stringify({ ids }),
    });
    toast(`批量推送 ok=${r.pushed} fail=${r.failed}`, r.failed ? "error" : "ok");
    loadAccounts();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "批量推送";
    }
  }
}

async function resetOne(id) {
  try {
    await api(`/api/accounts/${id}/reset`, { method: "POST" });
    toast(t("Reset to ready"), "ok");
    loadAccounts();
  } catch (e) {
    toast(e.message, "error");
  }
}

async function bulkReset() {
  const ids = selectedIds();
  if (!ids.length) return toast("请先勾选账号", "error");
  if (!confirm(`确认重置选中的 ${ids.length} 个账号为可用？`)) return;
  const btn = $("btn-bulk-reset");
  try {
    if (btn) {
      btn.disabled = true;
      btn.textContent = "重置中…";
    }
    const r = await api("/api/accounts/reset", {
      method: "POST",
      body: JSON.stringify({ ids }),
    });
    toast(`批量重置 ${r.reset || ids.length} 个`, "ok");
    loadAccounts();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "批量重置";
    }
  }
}

async function delOne(id) {
  if (!confirm(t("Confirm delete"))) return;
  try {
    await api(`/api/accounts/${id}`, { method: "DELETE" });
    toast(t("Deleted"), "ok");
    loadAccounts();
  } catch (e) {
    toast(e.message, "error");
  }
}

async function bulkDelete() {
  const ids = selectedIds();
  if (!ids.length) return toast("请先勾选账号", "error");
  if (!confirm(`确认删除选中的 ${ids.length} 个账号？不可恢复`)) return;
  const btn = $("btn-bulk-del");
  try {
    if (btn) {
      btn.disabled = true;
      btn.textContent = "删除中…";
    }
    const r = await api("/api/accounts/delete", {
      method: "POST",
      body: JSON.stringify({ ids }),
    });
    toast(`批量删除 ${r.deleted || ids.length} 个`, "ok");
    loadAccounts();
  } catch (e) {
    toast(e.message, "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "批量删除";
    }
  }
}

async function loadSettings() {
  try {
    const s = await api("/api/settings");
    $("set-base").value = s.g2a_base_url || "";
    $("set-user").value = s.g2a_admin_user || "admin";
    $("set-pass").value = "";
    $("set-pass").placeholder = s.g2a_admin_pass_set ? t("pass_set_keep") : t("pass_enter");
    $("set-target").value = s.g2a_target || "build";
    $("set-auto").checked = !!s.auto_refill_enabled;
    $("set-min").value = s.auto_refill_min ?? 5;
    $("set-batch").value = s.auto_refill_batch ?? 3;
    $("set-interval").value = s.auto_refill_interval_sec ?? 60;
    $("set-proxy").value = s.proxy || "";
  } catch (e) {
    toast(e.message, "error");
  }
}

async function saveSettings() {
  try {
    const body = {
      g2a_base_url: $("set-base").value.trim(),
      g2a_admin_user: $("set-user").value.trim(),
      g2a_target: $("set-target").value,
      auto_refill_enabled: $("set-auto").checked,
      auto_refill_min: Number($("set-min").value || 5),
      auto_refill_batch: Number($("set-batch").value || 3),
      auto_refill_interval_sec: Number($("set-interval").value || 60),
      proxy: $("set-proxy").value.trim(),
    };
    const pass = $("set-pass").value;
    if (pass) body.g2a_admin_pass = pass;
    await api("/api/settings", { method: "PUT", body: JSON.stringify(body) });
    $("settings-result").textContent = t("Settings saved");
    toast(t("Settings saved"), "ok");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function doImport() {
  try {
    const text = $("import-text").value;
    const r = await api("/api/accounts/import", {
      method: "POST",
      body: JSON.stringify({ text }),
    });
    $("import-result").textContent = `created=${r.created} updated=${r.updated} skipped=${r.skipped}`;
    toast(t("Import done"), "ok");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function pushReady() {
  try {
    // limit: 0 => push ALL ready accounts
    const r = await api("/api/accounts/push", {
      method: "POST",
      body: JSON.stringify({ all_ready: true, limit: 0 }),
    });
    toast(`${t("Push Ready")}: ok=${r.pushed} fail=${r.failed}`, r.failed ? "error" : "ok");
    if (state.page === "accounts") loadAccounts();
    if (state.page === "dashboard") loadDashboard();
  } catch (e) {
    toast(e.message, "error");
  }
}

async function runRefill() {
  try {
    const r = await api("/api/refill/run", { method: "POST" });
    toast(JSON.stringify(r), r.ok === false ? "error" : "ok");
    loadDashboard();
  } catch (e) {
    toast(e.message, "error");
  }
}

function refreshAll() {
  if (state.page === "dashboard") loadDashboard();
  if (state.page === "accounts") loadAccounts();
  if (state.page === "settings") loadSettings();
  if (state.page === "events") loadEventsFull();
}

function parseHash() {
  const raw = (location.hash || "#/").replace(/^#/, "") || "/";
  const path = raw.split("?")[0];
  return path.startsWith("/") ? path : `/${path}`;
}

async function route() {
  const path = parseHash();
  const initialized = await ensureSetupStatus();

  // force setup when not initialized
  if (!initialized && path !== "/setup" && path !== "/" && path !== "/docs" && path !== "/status" && path !== "/pricing") {
    location.hash = "#/setup";
    return;
  }
  if (initialized && path === "/setup") {
    location.hash = state.token ? "#/console" : "#/login";
    return;
  }

  if (path === "/" || path === "") {
    showView("home");
    loadHomeStats();
    requestAnimationFrame(() => initScrollAnimations($("view-home")));
    return;
  }
  if (path === "/docs") {
    showView("docs");
    return;
  }
  if (path === "/status") {
    showView("status");
    loadStatusPage();
    return;
  }
  if (path === "/pricing") {
    showView("pricing");
    return;
  }
  if (path === "/setup") {
    showView("setup");
    return;
  }
  if (path === "/login") {
    if (!initialized) {
      location.hash = "#/setup";
      return;
    }
    if (state.token) {
      location.hash = "#/console";
      return;
    }
    showView("login");
    return;
  }
  if (path.startsWith("/console")) {
    if (!initialized) {
      location.hash = "#/setup";
      return;
    }
    if (!state.token) {
      location.hash = "#/login";
      return;
    }
    showView("console");
    const sub = path.replace("/console", "").replace(/^\//, "") || "dashboard";
    const map = {
      "": "dashboard",
      dashboard: "dashboard",
      accounts: "accounts",
      import: "import",
      events: "events",
      settings: "settings",
      about: "about",
    };
    switchConsolePage(map[sub] || "dashboard");
    return;
  }
  showView("home");
  loadHomeStats();
}

function buildLangMenus() {
  const langs = window.GS_LANGS || [
    { code: "zh-CN", label: "简体中文" },
    { code: "en", label: "English" },
  ];
  ["lang-menu", "lang-menu-c"].forEach((id) => {
    const menu = $(id);
    if (!menu) return;
    menu.innerHTML = langs
      .map(
        (l) =>
          `<button type="button" class="dropdown-item" data-lang-code="${l.code}">` +
          `${escapeHtml(l.label)}` +
          `<svg class="check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 6 9 17l-5-5"/></svg>` +
          `</button>`
      )
      .join("");
    menu.querySelectorAll("[data-lang-code]").forEach((btn) => {
      btn.onclick = () => {
        if (typeof window.gsSetLang === "function") window.gsSetLang(btn.getAttribute("data-lang-code"));
        closeAllDropdowns();
        // re-render dynamic console titles / home stats labels
        if (state.page) {
          try {
            switchConsolePage(state.page);
          } catch (_) {}
        }
        loadHomeStats();
      };
    });
  });
}

function closeAllDropdowns() {
  document.querySelectorAll(".dropdown.open").forEach((d) => d.classList.remove("open"));
}

function buildCfgPresetGrid() {
  const grid = $("cfg-preset-grid");
  if (!grid) return;
  const presets = window.GS_THEME_PRESETS || [];
  const cur = (window.gsGetCustomization && window.gsGetCustomization().preset) || "default";
  grid.innerHTML = presets
    .map((p) => {
      const bg =
        p.value === "default"
          ? "linear-gradient(135deg,#f87171,#fbbf24,#34d399,#60a5fa,#a78bfa)"
          : `linear-gradient(135deg,${p.swatches[0]},${p.swatches[1] || p.swatches[0]})`;
      return (
        `<button type="button" class="cfg-preset${p.value === cur ? " active" : ""}" data-preset-value="${escapeHtml(p.value)}">` +
        `<div class="swatch" style="background:${escapeHtml(bg)}"></div>` +
        `<div class="label">${escapeHtml(p.name)}</div></button>`
      );
    })
    .join("");
  grid.querySelectorAll("[data-preset-value]").forEach((btn) => {
    btn.onclick = () => {
      if (typeof window.gsSetPreset === "function") window.gsSetPreset(btn.getAttribute("data-preset-value"));
    };
  });
}

function openConfigDrawer() {
  const el = $("config-drawer");
  if (!el) return;
  el.classList.remove("hidden");
  el.setAttribute("aria-hidden", "false");
  buildCfgPresetGrid();
  if (typeof window.gsApplyTheme === "function") window.gsApplyTheme();
  if (typeof window.gsApplyI18n === "function") window.gsApplyI18n();
}

function closeConfigDrawer() {
  const el = $("config-drawer");
  if (!el) return;
  el.classList.add("hidden");
  el.setAttribute("aria-hidden", "true");
}

function wireConfigDrawer() {
  const openBtn = $("btn-config");
  if (openBtn) openBtn.onclick = () => openConfigDrawer();
  const closeBtn = $("btn-config-close");
  if (closeBtn) closeBtn.onclick = () => closeConfigDrawer();
  const backdrop = $("config-backdrop");
  if (backdrop) backdrop.onclick = () => closeConfigDrawer();
  const reset = $("btn-config-reset");
  if (reset)
    reset.onclick = () => {
      if (typeof window.gsResetCustomization === "function") window.gsResetCustomization();
      buildCfgPresetGrid();
    };

  document.querySelectorAll("#config-drawer [data-theme-value]").forEach((btn) => {
    btn.onclick = () => {
      if (typeof window.gsSetTheme === "function") window.gsSetTheme(btn.getAttribute("data-theme-value"));
    };
  });
  document.querySelectorAll("#config-drawer [data-font]").forEach((btn) => {
    btn.onclick = () => window.gsSetFont && window.gsSetFont(btn.getAttribute("data-font"));
  });
  document.querySelectorAll("#config-drawer [data-radius]").forEach((btn) => {
    btn.onclick = () => window.gsSetRadius && window.gsSetRadius(btn.getAttribute("data-radius"));
  });
  document.querySelectorAll("#config-drawer [data-scale]").forEach((btn) => {
    btn.onclick = () => window.gsSetScale && window.gsSetScale(btn.getAttribute("data-scale"));
  });
  document.querySelectorAll("#config-drawer [data-sidebar-variant]").forEach((btn) => {
    btn.onclick = () => window.gsSetSidebarVariant && window.gsSetSidebarVariant(btn.getAttribute("data-sidebar-variant"));
  });
  document.querySelectorAll("#config-drawer [data-content-layout]").forEach((btn) => {
    btn.onclick = () => window.gsSetContentLayout && window.gsSetContentLayout(btn.getAttribute("data-content-layout"));
  });
}

/* Notification center */
let _notifTab = "events";
function relativeTime(iso) {
  if (!iso) return "";
  const t0 = Date.parse(iso);
  if (!t0) return iso;
  const sec = Math.floor((Date.now() - t0) / 1000);
  if (sec < 60) return t("Just now");
  if (sec < 3600) return `${Math.floor(sec / 60)}m`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h`;
  return `${Math.floor(sec / 86400)}d`;
}

async function loadNotifications() {
  const body = $("notif-body");
  if (!body) return;
  if (_notifTab === "system") {
    body.innerHTML = `<div class="notif-item"><span class="dot"></span><div><div class="msg">${escapeHtml(t("system_notice"))}</div><div class="time">${escapeHtml(t("Just now"))}</div></div></div>`;
    return;
  }
  if (!state.token) {
    body.innerHTML = `<div class="notif-empty">${escapeHtml(t("No notifications"))}</div>`;
    return;
  }
  try {
    const data = await api("/api/dashboard");
    const events = data.events || [];
    const dot = $("notif-dot");
    if (dot) {
      const hasWarn = events.some((e) => e.level === "error" || e.level === "warn");
      dot.classList.toggle("hidden", !hasWarn);
    }
    if (!events.length) {
      body.innerHTML = `<div class="notif-empty">${escapeHtml(t("No notifications"))}</div>`;
      return;
    }
    body.innerHTML = events
      .slice(0, 12)
      .map((e) => {
        const lvl = e.level || "info";
        return `<div class="notif-item"><span class="dot ${escapeHtml(lvl)}"></span><div><div class="msg">${escapeHtml(formatEventMessage(e))}</div><div class="time">${escapeHtml(relativeTime(e.created_at))}</div></div></div>`;
      })
      .join("");
  } catch {
    body.innerHTML = `<div class="notif-empty">${escapeHtml(t("No notifications"))}</div>`;
  }
}

function wireNotifications() {
  const btn = $("btn-notif");
  const root = $("notif-dropdown");
  if (!btn || !root) return;
  btn.onclick = (e) => {
    e.stopPropagation();
    const open = root.classList.contains("open");
    closeAllDropdowns();
    if (!open) {
      root.classList.add("open");
      loadNotifications();
    }
  };
  document.querySelectorAll("[data-notif-tab]").forEach((tab) => {
    tab.onclick = (e) => {
      e.stopPropagation();
      _notifTab = tab.getAttribute("data-notif-tab") || "events";
      document.querySelectorAll("[data-notif-tab]").forEach((x) => x.classList.toggle("active", x === tab));
      loadNotifications();
    };
  });
}

/* Sidebar drill-in (settings nested view) */
function setSidebarView(view, anim) {
  const root = $("sidebar-view-root");
  const settings = $("sidebar-view-settings");
  const header = $("sidebar-view-header");
  const wrap = $("sidebar-views");
  if (!root || !settings) return;
  if (wrap && anim) {
    wrap.setAttribute("data-anim", anim);
    setTimeout(() => wrap.removeAttribute("data-anim"), 300);
  }
  const isSettings = view === "settings";
  root.classList.toggle("hidden", isSettings);
  settings.classList.toggle("hidden", !isSettings);
  if (header) header.classList.toggle("hidden", !isSettings);
}

function wireSidebarDrillIn() {
  const back = $("sidebar-back");
  if (back) {
    back.onclick = () => {
      location.hash = "#/console";
    };
  }
  document.querySelectorAll("[data-drill='settings']").forEach((el) => {
    el.addEventListener("click", () => {
      /* hash routing will switch view; drill-in applied in switchConsolePage */
    });
  });
}

function wireThemeLangDropdowns() {
  buildLangMenus();

  function bindDropdown(rootId, btnId) {
    const root = $(rootId);
    const btn = $(btnId);
    if (!root || !btn) return;
    btn.onclick = (e) => {
      e.stopPropagation();
      const open = root.classList.contains("open");
      closeAllDropdowns();
      if (!open) root.classList.add("open");
    };
  }
  bindDropdown("lang-dropdown", "lang-btn");
  bindDropdown("lang-dropdown-c", "lang-btn-c");
  bindDropdown("theme-dropdown", "theme-btn");
  bindDropdown("theme-dropdown-c", "theme-btn-c");
  bindDropdown("profile-dropdown", "profile-btn");

  document.querySelectorAll("[data-theme-value]").forEach((btn) => {
    // skip config drawer tiles (wired separately)
    if (btn.closest("#config-drawer")) return;
    btn.onclick = (e) => {
      e.stopPropagation();
      if (typeof window.gsSetTheme === "function") window.gsSetTheme(btn.getAttribute("data-theme-value"));
      closeAllDropdowns();
    };
  });

  document.addEventListener("click", () => closeAllDropdowns());
  if (typeof window.gsApplyTheme === "function") window.gsApplyTheme();
  if (typeof window.gsApplyI18n === "function") window.gsApplyI18n();
}

/* New API command palette (⌘K / Ctrl+K) */
let _cmdkIndex = 0;
function cmdkItems() {
  return [
    { group: t("cmdk_pages"), title: t("Dashboard"), ico: "▦", hash: "#/console", page: "dashboard" },
    { group: t("cmdk_pages"), title: t("Stock"), ico: "☰", hash: "#/console/accounts", page: "accounts" },
    { group: t("cmdk_pages"), title: t("Import"), ico: "＋", hash: "#/console/import", page: "import" },
    { group: t("cmdk_pages"), title: t("Events"), ico: "◎", hash: "#/console/events", page: "events" },
    { group: t("cmdk_pages"), title: t("Settings"), ico: "⚙", hash: "#/console/settings", page: "settings" },
    { group: t("cmdk_pages"), title: t("About"), ico: "ⓘ", hash: "#/console/about", page: "about" },
    { group: t("cmdk_pages"), title: t("Home"), ico: "←", hash: "#/", page: "home" },
    { group: t("cmdk_actions"), title: t("Refresh"), ico: "↻", action: "refresh" },
    { group: t("cmdk_actions"), title: t("Refill Now"), ico: "⚡", action: "refill" },
    { group: t("cmdk_actions"), title: t("Push Ready"), ico: "↑", action: "push" },
    { group: t("cmdk_actions"), title: t("Sign out"), ico: "⎋", action: "logout" },
  ];
}

function openCmdk() {
  const root = $("cmdk");
  if (!root) return;
  root.classList.remove("hidden");
  root.setAttribute("aria-hidden", "false");
  renderCmdkList("");
  const input = $("cmdk-input");
  if (input) {
    input.value = "";
    setTimeout(() => input.focus(), 10);
  }
}

function closeCmdk() {
  const root = $("cmdk");
  if (!root) return;
  root.classList.add("hidden");
  root.setAttribute("aria-hidden", "true");
}

function renderCmdkList(q) {
  const list = $("cmdk-list");
  if (!list) return;
  const query = String(q || "").trim().toLowerCase();
  const items = cmdkItems().filter((it) => !query || it.title.toLowerCase().includes(query) || (it.group || "").toLowerCase().includes(query));
  _cmdkIndex = 0;
  let html = "";
  let lastGroup = "";
  items.forEach((it, i) => {
    if (it.group !== lastGroup) {
      html += `<div class="cmdk-group">${escapeHtml(it.group)}</div>`;
      lastGroup = it.group;
    }
    html +=
      `<button type="button" class="cmdk-item${i === 0 ? " active" : ""}" data-cmdk-i="${i}">` +
      `<span class="ico">${escapeHtml(it.ico || "")}</span><span>${escapeHtml(it.title)}</span>` +
      `</button>`;
  });
  list.innerHTML = html || `<div class="muted" style="padding:.75rem">${escapeHtml(t("No data"))}</div>`;
  list._items = items;
  list.querySelectorAll(".cmdk-item").forEach((btn) => {
    btn.onclick = () => runCmdkItem(items[Number(btn.getAttribute("data-cmdk-i"))]);
  });
}

function highlightCmdk(delta) {
  const list = $("cmdk-list");
  if (!list || !list._items || !list._items.length) return;
  const n = list._items.length;
  _cmdkIndex = (_cmdkIndex + delta + n) % n;
  list.querySelectorAll(".cmdk-item").forEach((el, i) => el.classList.toggle("active", i === _cmdkIndex));
  const active = list.querySelector(".cmdk-item.active");
  if (active) active.scrollIntoView({ block: "nearest" });
}

function runCmdkItem(it) {
  if (!it) return;
  closeCmdk();
  if (it.action === "refresh") return refreshAll();
  if (it.action === "refill") return runRefill();
  if (it.action === "push") return pushReady();
  if (it.action === "logout") return logout(true);
  if (it.hash) location.hash = it.hash;
}

function wireCmdk() {
  const btn = $("btn-cmdk");
  if (btn) btn.onclick = () => openCmdk();
  const backdrop = $("cmdk-backdrop");
  if (backdrop) backdrop.onclick = () => closeCmdk();
  const input = $("cmdk-input");
  if (input) {
    input.addEventListener("input", () => renderCmdkList(input.value));
    input.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        highlightCmdk(1);
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        highlightCmdk(-1);
      } else if (e.key === "Enter") {
        e.preventDefault();
        const list = $("cmdk-list");
        if (list && list._items) runCmdkItem(list._items[_cmdkIndex]);
      } else if (e.key === "Escape") {
        closeCmdk();
      }
    });
  }
  document.addEventListener("keydown", (e) => {
    const mod = e.metaKey || e.ctrlKey;
    if (mod && (e.key === "k" || e.key === "K")) {
      e.preventDefault();
      if (!state.token && location.hash.startsWith("#/console")) return;
      const root = $("cmdk");
      if (root && !root.classList.contains("hidden")) closeCmdk();
      else openCmdk();
    }
    if (e.key === "Escape") closeCmdk();
  });
  // platform kbd label
  document.querySelectorAll(".kbd-mod").forEach((el) => {
    el.textContent = /Mac|iPhone|iPad/.test(navigator.platform || "") ? "⌘" : "Ctrl";
  });
}

function bind() {
  const header = $("pub-header");
  const onScroll = () => {
    if (!header) return;
    header.classList.toggle("scrolled", window.scrollY > 20);
  };
  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();
  wireThemeLangDropdowns();
  wireCmdk();
  wireConfigDrawer();
  wireNotifications();
  wireSidebarDrillIn();
  if (typeof window.gsApplyI18n === "function") window.gsApplyI18n();

  $("btn-login").onclick = doLogin;
  $("login-pass").addEventListener("keydown", (e) => e.key === "Enter" && doLogin());
  if ($("btn-setup")) $("btn-setup").onclick = doSetup;
  if ($("btn-logout")) $("btn-logout").onclick = () => logout(true);
  if ($("btn-refresh")) $("btn-refresh").onclick = refreshAll;
  if ($("btn-refill")) $("btn-refill").onclick = runRefill;
  $("btn-import").onclick = doImport;
  $("btn-save-settings").onclick = saveSettings;
  $("btn-search").onclick = () => {
    state.accountsPage = 1;
    loadAccounts();
  };
  const chkAll = $("chk-all");
  if (chkAll) {
    chkAll.onchange = () => {
      document.querySelectorAll("#account-tbody .acc-check").forEach((c) => {
        c.checked = chkAll.checked;
      });
      updateSelectionUI();
    };
  }
  if ($("btn-bulk-probe")) $("btn-bulk-probe").onclick = bulkProbe;
  if ($("btn-bulk-dl")) $("btn-bulk-dl").onclick = bulkDownload;
  if ($("btn-bulk-push")) $("btn-bulk-push").onclick = bulkPush;
  if ($("btn-bulk-reset")) $("btn-bulk-reset").onclick = bulkReset;
  if ($("btn-bulk-del")) $("btn-bulk-del").onclick = bulkDelete;
  $("btn-push-ready").onclick = pushReady;
  if ($("btn-push-ready-dash")) $("btn-push-ready-dash").onclick = pushReady;
  $("btn-events-refresh").onclick = loadEventsFull;
  $("btn-prev").onclick = () => {
    if (state.accountsPage > 1) {
      state.accountsPage -= 1;
      loadAccounts();
    }
  };
  $("btn-next").onclick = () => {
    const pages = Math.max(1, Math.ceil(state.accountsTotal / state.pageSize));
    if (state.accountsPage < pages) {
      state.accountsPage += 1;
      loadAccounts();
    }
  };

  const sideBtn = $("btn-sidebar-toggle");
  if (sideBtn) {
    sideBtn.onclick = () => {
      const shell = document.querySelector(".auth-shell");
      if (shell) shell.classList.toggle("sidebar-collapsed");
    };
  }

  document.querySelectorAll("[data-goto]").forEach((el) => {
    el.addEventListener("click", () => {
      const page = el.getAttribute("data-goto");
      location.hash = page === "dashboard" ? "#/console" : `#/console/${page}`;
    });
  });

  document.querySelectorAll(".app-sidebar .nav-item[data-page], .top-nav-link[data-page]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.preventDefault();
      const page = el.dataset.page;
      location.hash = page === "dashboard" ? "#/console" : `#/console/${page}`;
    });
  });

  // home CTA: if not initialized go setup
  document.querySelectorAll('a[href="#/login"]').forEach((a) => {
    a.addEventListener("click", async (e) => {
      const initialized = await ensureSetupStatus();
      if (!initialized) {
        e.preventDefault();
        location.hash = "#/setup";
      }
    });
  });

  window.addEventListener("hashchange", () => {
    route();
  });
}

window.pushOne = pushOne;
window.resetOne = resetOne;
window.delOne = delOne;
window.downloadG2a = downloadG2a;
window.probeOne = probeOne;
window.bulkProbe = bulkProbe;
window.bulkDownload = bulkDownload;
window.bulkPush = bulkPush;
window.bulkReset = bulkReset;
window.bulkDelete = bulkDelete;

bind();
route();
