import { $, esc } from "./core.js";
import { closeOverlay, openOverlay } from "./ui-shell.js";

const THREADS_KEY = "venue_ai_threads_v1";
const MODEL_KEY = "venue_ai_model_v1";
const MAX_THREADS = 20;
const MAX_MSGS_PER_THREAD = 24;

const TAB_STARTERS = {
  overview: [
    "How is my Venue's 12V battery & range right now?",
    "Any alerts or issues I should check?",
    "Give me a 30-second health snapshot",
  ],
  fuel: [
    "Which station gave me the best real km/L?",
    "Compare my E20 / 91 vs XP95 / 95 cost per km",
    "Draft a fill-up of ₹2000 for 19.6 L",
  ],
  journeys: [
    "Compare my last 2 trips side by side",
    "Summarize my longest recorded trips",
    "What was my average speed & fuel cost lately?",
  ],
  costs: [
    "Break down my total cost per km (TCO)",
    "Am I on pace for my monthly fuel budget?",
    "Draft a ₹150 Parking expense note",
  ],
  smart: [
    "Can my current tank cover a 180 km highway trip?",
    "Explain my efficiency drift & fuel trend",
    "How can I improve city mileage?",
  ],
  health: [
    "What service or documents are coming due soon?",
    "Analyze my 12V self-discharge forecast",
    "Draft a PUC check reminder",
  ],
  reports: [
    "Summarize my fuel spend & mileage snapshot",
    "How does my real economy compare to MID?",
  ],
};

let ctxDeps = null;
let threads = [];
let activeThreadId = null;
let streamCtrl = null;
let showHistory = false;
let insightsLoadedAt = 0;
let cachedInsights = [];
let modelsLoaded = false;
let selectedModel = "";
let isExpanded = false;

function loadSelectedModel() {
  try {
    selectedModel = String(localStorage.getItem(MODEL_KEY) || "").trim();
  } catch {
    selectedModel = "";
  }
}

function saveSelectedModel(val) {
  selectedModel = String(val || "").trim();
  try {
    if (selectedModel) localStorage.setItem(MODEL_KEY, selectedModel);
    else localStorage.removeItem(MODEL_KEY);
  } catch {
    // ignore storage errors
  }
  const hint = $("aiModelHint");
  if (hint) hint.textContent = selectedModel ? "Fallback if 429/404" : "Auto fallback";
}

function populateModelSelect(items, defaultModel) {
  const sel = $("aiModelSelect");
  if (!sel) return;
  const autoLabel = defaultModel ? `Auto (${defaultModel})` : "Auto (Default)";
  const opts = [`<option value="">${esc(autoLabel)}</option>`];
  const seen = new Set();
  for (const m of (items || [])) {
    const id = String(m?.id || "").trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const lbl = String(m?.label || id).trim();
    const show = lbl.toLowerCase() === id.toLowerCase() ? id : `${lbl} (${id})`;
    opts.push(`<option value="${esc(id)}">${esc(show)}</option>`);
  }
  if (selectedModel && !seen.has(selectedModel)) {
    opts.push(`<option value="${esc(selectedModel)}">${esc(selectedModel)}</option>`);
  }
  sel.innerHTML = opts.join("");
  sel.value = selectedModel;
  const hint = $("aiModelHint");
  if (hint) hint.textContent = selectedModel ? "Fallback if 429/404" : "Auto fallback";
}

async function fetchModels() {
  if (modelsLoaded || !ctxDeps || ctxDeps.isDemo()) return;
  try {
    const resp = await fetch("/api/ai/models", { cache: "no-store" });
    if (!resp.ok) return;
    const j = await resp.json();
    if (!j || !Array.isArray(j.models)) return;
    modelsLoaded = true;
    populateModelSelect(j.models, j.default_model || "");
  } catch {
    // offline — leave Auto option intact
  }
}

function loadThreads() {
  try {
    const raw = localStorage.getItem(THREADS_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    threads = Array.isArray(parsed) ? parsed.slice(0, MAX_THREADS) : [];
  } catch {
    threads = [];
  }
}

function saveThreads() {
  try {
    localStorage.setItem(THREADS_KEY, JSON.stringify(threads.slice(0, MAX_THREADS)));
  } catch {
    // storage quota full — ignore cleanly
  }
}

function getActiveThread() {
  if (!activeThreadId) return null;
  return threads.find((t) => t.id === activeThreadId) || null;
}

function ensureThread(seedTitle) {
  let th = getActiveThread();
  if (!th) {
    th = {
      id: `th_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      title: String(seedTitle || "New chat").slice(0, 56),
      updatedAt: new Date().toISOString(),
      messages: [],
    };
    threads.unshift(th);
    activeThreadId = th.id;
  }
  return th;
}

/** Escape HTML first, then apply minimal safe markdown (**bold**, `code`, bullets). */
function renderSafeMd(raw) {
  const safe = esc(String(raw || ""));
  const lines = safe.split(/\r?\n/);
  const out = [];
  let inList = false;
  const fmtInline = (s) =>
    s
      .replace(/`([^`]{1,80})`/g, '<code class="ai-code">$1</code>')
      .replace(/\*\*([^*]{1,120})\*\*/g, "<strong>$1</strong>");
  for (const line of lines) {
    const trimmed = line.trim();
    const bullet = /^[-*•]\s+(.*)/.exec(trimmed);
    if (bullet) {
      if (!inList) {
        out.push('<ul class="ai-list">');
        inList = true;
      }
      out.push(`<li>${fmtInline(bullet[1])}</li>`);
    } else {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
      if (!trimmed) {
        out.push('<div class="ai-gap"></div>');
      } else {
        out.push(`<p>${fmtInline(trimmed)}</p>`);
      }
    }
  }
  if (inList) out.push("</ul>");
  return out.join("");
}

function relTime(iso) {
  const ms = Date.parse(iso || "");
  if (!Number.isFinite(ms)) return "";
  const mins = Math.floor((Date.now() - ms) / 60000);
  if (mins < 1) return "now";
  if (mins < 60) return `${mins}m`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h`;
  return `${Math.floor(hrs / 24)}d`;
}

function renderPrivacyAndContext() {
  const deps = ctxDeps;
  if (!deps) return;
  const ui = deps.getContext();
  const pill = $("aiContextBadge");
  if (pill) {
    pill.textContent = `Context: ${ui.active_tab}${ui.selected_trip_id ? ` · Trip #${ui.selected_trip_id}` : ""}`;
  }
  const privBadge = $("aiPrivacyBadge");
  if (privBadge) {
    privBadge.classList.toggle("hidden", !ui.privacy_mode);
  }
}

function renderStarters() {
  const wrap = $("aiStarterChips");
  if (!wrap || !ctxDeps) return;
  const ui = ctxDeps.getContext();
  const chips = TAB_STARTERS[ui.active_tab] || TAB_STARTERS.overview;
  wrap.innerHTML = chips
    .map((q) => `<button type="button" class="ai-chip" data-ai-prompt="${esc(q)}">${esc(q)}</button>`)
    .join("");
  wrap.querySelectorAll("[data-ai-prompt]").forEach((btn) => {
    btn.addEventListener("click", () => void sendMessage(btn.dataset.aiPrompt));
  });
}

function renderInsights() {
  const wrap = $("aiInsightsStrip");
  if (!wrap) return;
  if (!cachedInsights.length) {
    wrap.classList.add("hidden");
    wrap.innerHTML = "";
    return;
  }
  wrap.classList.remove("hidden");
  wrap.innerHTML = cachedInsights
    .map((c) => {
      const tone = c.severity === "danger" ? "is-danger" : c.severity === "warning" ? "is-warn" : "is-info";
      return `<button type="button" class="ai-insight-card ${tone}" data-ai-prompt="${esc(c.prompt || "")}">
        <span class="ai-insight-title">${esc(c.title || "Insight")}</span>
        <span class="ai-insight-detail">${esc(c.detail || "")}</span>
      </button>`;
    })
    .join("");
  wrap.querySelectorAll("[data-ai-prompt]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.dataset.aiPrompt;
      if (p) void sendMessage(p);
    });
  });
}

function renderHistory() {
  const panel = $("aiHistoryPanel");
  const list = $("aiHistoryList");
  if (!panel || !list) return;
  panel.classList.toggle("hidden", !showHistory);
  if (!showHistory) return;
  if (!threads.length) {
    list.innerHTML = '<div class="text-xs text-muted p-2">No saved conversations yet.</div>';
    return;
  }
  list.innerHTML = threads
    .map((th) => {
      const active = th.id === activeThreadId;
      return `<div class="ai-hist-row ${active ? "is-active" : ""}">
        <button type="button" class="ai-hist-open" data-th-open="${esc(th.id)}">
          <span class="ai-hist-title">${esc(th.title || "Chat")}</span>
          <span class="ai-hist-meta">${esc(relTime(th.updatedAt))} · ${(th.messages || []).length} msgs</span>
        </button>
        <button type="button" class="ai-hist-del" data-th-del="${esc(th.id)}" aria-label="Delete conversation">×</button>
      </div>`;
    })
    .join("");
  list.querySelectorAll("[data-th-open]").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeThreadId = btn.dataset.thOpen;
      showHistory = false;
      renderHistory();
      renderMessages();
    });
  });
  list.querySelectorAll("[data-th-del]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = btn.dataset.thDel;
      threads = threads.filter((t) => t.id !== id);
      if (activeThreadId === id) activeThreadId = threads[0]?.id || null;
      saveThreads();
      renderHistory();
      renderMessages();
    });
  });
}

function renderActionCard(a, msgId, idx) {
  const payloadJson = esc(JSON.stringify(a));
  const btnLbl =
    a.kind === "navigate_to_tab" ? (a.title || "Open View")
      : a.kind === "draft_fuel_log" ? "Open Fill-Up Form"
        : a.kind === "draft_expense" ? "Open Expense Form"
          : a.kind === "draft_reminder" ? "Save Reminder"
            : a.kind === "draft_parking_note" ? "Save Parking Note"
              : "Review";
  return `<div class="ai-action-card" data-msg-id="${esc(msgId)}" data-act-idx="${idx}">
    <div class="ai-action-head">
      <span class="ai-action-title">${esc(a.title || "Suggested action")}</span>
      <span class="ai-action-tag">Review</span>
    </div>
    <div class="ai-action-summary">${esc(a.summary || "")}</div>
    <button type="button" class="btn btn-sm btn-primary ai-action-btn" data-ai-action="${payloadJson}">${esc(btnLbl)}</button>
  </div>`;
}

function renderMessages() {
  const feed = $("aiMessages");
  const welcome = $("aiWelcome");
  if (!feed) return;
  const th = getActiveThread();
  const msgs = th?.messages || [];
  if (welcome) welcome.classList.toggle("hidden", msgs.length > 0);
  feed.innerHTML = msgs
    .map((m) => {
      if (m.role === "user") {
        return `<div class="ai-bubble ai-bubble-user">${esc(m.text)}</div>`;
      }
      if (m.role === "error") {
        return `<div class="ai-bubble ai-bubble-error">
          <div>${esc(m.text)}</div>
          ${m.retryPrompt ? `<button type="button" class="btn btn-sm ai-mini-btn" data-ai-retry="${esc(m.retryPrompt)}">Retry</button>` : ""}
        </div>`;
      }
      const statusHtml = m.statusLabel ? `<div class="ai-tool-pill">${esc(m.statusLabel)}</div>` : "";
      const bodyHtml = m.text ? renderSafeMd(m.text) : (m.streaming ? '<div class="ai-typing">Thinking…</div>' : "");
      const actionsHtml = (m.actions || []).map((a, i) => renderActionCard(a, m.id, i)).join("");
      const metaParts = [];
      if (m.model) metaParts.push(esc(m.model));
      if (typeof m.elapsed_s === "number") metaParts.push(`${m.elapsed_s.toFixed(1)}s`);
      if (Array.isArray(m.tools_used) && m.tools_used.length) metaParts.push(`${m.tools_used.length} tool${m.tools_used.length === 1 ? "" : "s"}`);
      const footerHtml = !m.streaming && m.text
        ? `<div class="ai-msg-footer">
            <span class="ai-msg-meta">${metaParts.join(" · ")}</span>
            <button type="button" class="ai-copy-btn" data-ai-copy="${esc(m.text)}">Copy</button>
          </div>`
        : "";
      return `<div class="ai-bubble ai-bubble-assistant">${statusHtml}<div class="ai-md">${bodyHtml}</div>${actionsHtml}${footerHtml}</div>`;
    })
    .join("");

  feed.querySelectorAll("[data-ai-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.aiCopy || "");
        ctxDeps?.showToast("Copied response.", "success");
      } catch {
        ctxDeps?.showToast("Copy unavailable.", "warning");
      }
    });
  });
  feed.querySelectorAll("[data-ai-retry]").forEach((btn) => {
    btn.addEventListener("click", () => void sendMessage(btn.dataset.aiRetry));
  });
  feed.querySelectorAll("[data-ai-action]").forEach((btn) => {
    btn.addEventListener("click", () => {
      try {
        const action = JSON.parse(btn.dataset.aiAction || "{}");
        void ctxDeps?.handleAction(action, btn);
      } catch {
        ctxDeps?.showToast("Invalid action payload.", "warning");
      }
    });
  });
  feed.scrollTop = feed.scrollHeight;
}

function setComposerBusy(busy) {
  const sendBtn = $("aiSendBtn");
  const stopBtn = $("aiStopBtn");
  const input = $("aiInput");
  if (sendBtn) sendBtn.classList.toggle("hidden", busy);
  if (stopBtn) stopBtn.classList.toggle("hidden", !busy);
  if (input) input.disabled = busy;
}

async function fetchInsights(force = false) {
  if (!ctxDeps || ctxDeps.isDemo()) {
    cachedInsights = [
      {
        id: "demo-1",
        severity: "info",
        category: "overview",
        title: "Demo Mode Active",
        detail: "Exit Demo Mode to query your live vehicle telemetry.",
        prompt: "",
      },
    ];
    renderInsights();
    return;
  }
  if (!force && Date.now() - insightsLoadedAt < 60_000 && cachedInsights.length) {
    renderInsights();
    return;
  }
  try {
    const ui = ctxDeps.getContext();
    const qs = new URLSearchParams({ period: ui.active_period || "all" });
    if (ui.vehicle_id) qs.set("vehicle_id", String(ui.vehicle_id));
    const r = await fetch(`/api/ai/insights?${qs.toString()}`);
    if (!r.ok) return;
    const j = await r.json();
    cachedInsights = Array.isArray(j.insights) ? j.insights : [];
    insightsLoadedAt = Date.now();
    const note = $("aiUnconfiguredNote");
    if (note) note.classList.toggle("hidden", Boolean(j.configured));
    renderInsights();
  } catch {
    // offline — keep UI calm
  }
}

async function sendMessage(rawPrompt) {
  if (!ctxDeps || streamCtrl) return;
  const text = String(rawPrompt ?? $("aiInput")?.value ?? "").trim();
  if (!text) return;
  if (ctxDeps.isDemo()) {
    ctxDeps.showToast("Exit Demo Mode to chat with AI Copilot about your real vehicle.", "info");
    return;
  }
  if (!navigator.onLine) {
    ctxDeps.showToast("You're offline — reconnect to use AI Copilot.", "warning");
    return;
  }
  const input = $("aiInput");
  if (input && rawPrompt == null) input.value = "";

  const th = ensureThread(text);
  const historyForServer = th.messages
    .filter((m) => (m.role === "user" || m.role === "assistant") && m.text)
    .slice(-10)
    .map((m) => ({ role: m.role, text: m.text }));

  th.messages.push({ id: `u_${Date.now()}`, role: "user", text, ts: new Date().toISOString() });
  const assistantMsg = {
    id: `a_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`,
    role: "assistant",
    text: "",
    statusLabel: "",
    actions: [],
    tools_used: [],
    streaming: true,
    ts: new Date().toISOString(),
  };
  th.messages.push(assistantMsg);
  th.updatedAt = new Date().toISOString();
  if (th.messages.length > MAX_MSGS_PER_THREAD) th.messages = th.messages.slice(-MAX_MSGS_PER_THREAD);
  saveThreads();
  renderMessages();

  const ctrl = new AbortController();
  streamCtrl = ctrl;
  setComposerBusy(true);

  try {
    const resp = await fetch("/api/ai/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify({
        message: text,
        history: historyForServer,
        ui_context: ctxDeps.getContext(),
        model: selectedModel || undefined,
        stream: true,
      }),
      signal: ctrl.signal,
    });
    if (resp.status === 401) {
      window.location.href = "/login";
      return;
    }
    const ctype = resp.headers.get("content-type") || "";
    if (!resp.ok || !ctype.includes("text/event-stream") || !resp.body) {
      const errJson = await resp.json().catch(() => ({}));
      const msg = errJson.error || `AI request failed (HTTP ${resp.status}).`;
      th.messages[th.messages.length - 1] = {
        id: assistantMsg.id,
        role: "error",
        text: msg,
        retryPrompt: text,
        ts: new Date().toISOString(),
      };
      saveThreads();
      renderMessages();
      return;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";
    let curEvent = "message";

    const handleEvent = (evName, rawData) => {
      let data = {};
      try { data = JSON.parse(rawData); } catch { return; }
      if (evName === "status") {
        assistantMsg.statusLabel = data.label || "";
      } else if (evName === "delta") {
        assistantMsg.statusLabel = "";
        assistantMsg.text += data.text || "";
      } else if (evName === "action") {
        assistantMsg.actions = [...(assistantMsg.actions || []), data];
      } else if (evName === "done") {
        assistantMsg.statusLabel = "";
        assistantMsg.streaming = false;
        assistantMsg.model = data.model || "";
        assistantMsg.elapsed_s = data.elapsed_s;
        assistantMsg.tools_used = data.tools_used || [];
        if (!assistantMsg.text && data.response) assistantMsg.text = data.response;
      } else if (evName === "error") {
        th.messages[th.messages.length - 1] = {
          id: assistantMsg.id,
          role: "error",
          text: data.error || "AI service error.",
          retryPrompt: text,
          ts: new Date().toISOString(),
        };
      }
      renderMessages();
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const lines = buf.split(/\r?\n/);
      buf = lines.pop() || "";
      for (const line of lines) {
        if (line.startsWith("event:")) {
          curEvent = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          handleEvent(curEvent, line.slice(5).trim());
        } else if (!line.trim()) {
          curEvent = "message";
        }
      }
    }
    assistantMsg.streaming = false;
    assistantMsg.statusLabel = "";
    th.updatedAt = new Date().toISOString();
    saveThreads();
    renderMessages();
  } catch (err) {
    if (err?.name === "AbortError") {
      assistantMsg.streaming = false;
      assistantMsg.statusLabel = "Stopped";
      if (!assistantMsg.text) assistantMsg.text = "Generation stopped.";
      saveThreads();
      renderMessages();
    } else {
      th.messages[th.messages.length - 1] = {
        id: assistantMsg.id,
        role: "error",
        text: "Network error — AI response interrupted.",
        retryPrompt: text,
        ts: new Date().toISOString(),
      };
      saveThreads();
      renderMessages();
    }
  } finally {
    streamCtrl = null;
    setComposerBusy(false);
  }
}

export function openAiDrawer() {
  if (!ctxDeps || !ctxDeps.isEnabled()) return;
  renderPrivacyAndContext();
  renderStarters();
  renderMessages();
  renderHistory();
  openOverlay("aiDrawerBackdrop", { origin: $("openAiDrawerBtn"), focusEl: $("aiInput") });
  void fetchInsights(false);
  void fetchModels();
}

export function closeAiDrawer() {
  void closeOverlay("aiDrawerBackdrop", { force: true });
}

export function clearAiHistoryForPrivacy() {
  cachedInsights = [];
  renderInsights();
}

export function initAiAssistant(deps) {
  ctxDeps = deps;
  loadThreads();
  loadSelectedModel();
  activeThreadId = threads[0]?.id || null;
  populateModelSelect([], "");

  $("aiModelSelect")?.addEventListener("change", (e) => {
    saveSelectedModel(e.target?.value || "");
  });

  $("openAiDrawerBtn")?.addEventListener("click", openAiDrawer);
  $("aiFabBtn")?.addEventListener("click", openAiDrawer);
  $("closeAiDrawerBtn")?.addEventListener("click", closeAiDrawer);
  $("aiDrawerBackdrop")?.addEventListener("click", (e) => {
    if (e.target === $("aiDrawerBackdrop")) closeAiDrawer();
  });
  $("aiExpandBtn")?.addEventListener("click", () => {
    isExpanded = !isExpanded;
    $("aiDrawer")?.classList.toggle("is-wide", isExpanded);
    $("aiExpandBtn").textContent = isExpanded ? "Compact" : "Wide";
  });
  $("aiNewThreadBtn")?.addEventListener("click", () => {
    if (streamCtrl) streamCtrl.abort();
    activeThreadId = null;
    showHistory = false;
    renderHistory();
    renderStarters();
    renderMessages();
    $("aiInput")?.focus();
  });
  $("aiHistoryToggleBtn")?.addEventListener("click", () => {
    showHistory = !showHistory;
    renderHistory();
  });
  $("aiClearAllBtn")?.addEventListener("click", () => {
    threads = [];
    activeThreadId = null;
    saveThreads();
    renderHistory();
    renderMessages();
  });
  $("aiStopBtn")?.addEventListener("click", () => {
    if (streamCtrl) streamCtrl.abort();
  });
  $("aiComposer")?.addEventListener("submit", (e) => {
    e.preventDefault();
    void sendMessage();
  });
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "j") {
      if (!ctxDeps?.isEnabled()) return;
      const tag = (document.activeElement?.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select") {
        if (document.activeElement?.id !== "aiInput") return;
      }
      e.preventDefault();
      if ($("aiDrawerBackdrop")?.classList.contains("hidden")) openAiDrawer();
      else closeAiDrawer();
    }
  });
}
