const state = {
  conversations: [],
  selectedId: null,
  selectedDetail: null,
  composerMode: "customer", // customer | agent
  brands: [],
};

const $ = (id) => document.getElementById(id);

function showToast(msg, ms = 3200) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), ms);
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (!res.ok) {
    let err = res.statusText;
    try { const j = await res.json(); err = j.detail || JSON.stringify(j); } catch {}
    throw new Error(err);
  }
  return res.json();
}

function escapeHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtTime(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  } catch { return ""; }
}

function badgeClass(val) {
  const v = String(val || "").toLowerCase();
  if (["resolved", "reattempt", "address_update", "prepaid"].includes(v)) return "chip-resolved";
  if (["rto", "rto_confirmed"].includes(v)) return "chip-rto";
  if (["opted_out", "closed_abusive"].includes(v)) return "chip-opted_out";
  if (["escalated", "human_takeover", "reminded"].includes(v)) return "chip-escalated";
  return "";
}

/* -------------------- Tabs -------------------- */
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    $(`tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "brands") loadBrands();
    if (btn.dataset.tab === "eval") { loadEvalReport(); loadAuditLogs(); }
  });
});

/* -------------------- Metrics & Queue -------------------- */
async function loadMetrics() {
  const m = await api("/api/metrics");
  $("m-contacted").textContent = m.contacted;
  $("m-contact-rate").textContent = `Reply rate ${m.contact_rate_pct}%`;
  $("m-resolved").textContent = m.resolved;
  $("m-total").textContent = `of ${m.total} NDRs`;
  $("m-rescue-pct").textContent = `${m.rescue_rate_pct}%`;
  $("m-rescued-count").textContent = `${m.contacted_within_sla_pct ?? "–"}% contacted in 30 min · ${m.delivered} delivered · ${m.recovery_accepted} accepted · ${m.payment_pending} payment pending${m.dry_run ? " · DRY RUN" : ""}`;
  $("m-rto-pct").textContent = `${m.rto_rate_pct}%`;
  $("m-rto-count").textContent = `${m.rto} RTO confirmed`;
  $("m-ttr").textContent = `${m.median_time_to_resolve_min}m`;
  $("m-cost").textContent = `₹${m.cost_per_rescued_inr}`;
  const [lo, hi] = m.estimated_freight_saved_inr || [0, 0];
  $("m-saved").textContent = `Saved ₹${lo.toLocaleString()}–₹${hi.toLocaleString()}`;
}

async function loadQueue() {
  const params = new URLSearchParams();
  const q = $("filter-q").value.trim();
  const st = $("filter-state").value;
  const lg = $("filter-lang").value;
  const rc = $("filter-reason").value;
  const br = $("filter-brand").value;
  if (q) params.set("q", q);
  if (st) params.set("state", st);
  if (lg) params.set("language", lg);
  if (rc) params.set("reason", rc);
  if (br) params.set("brand", br);

  const data = await api(`/api/conversations?${params.toString()}`);
  state.conversations = data.items || [];
  renderQueue();
}

function renderQueue() {
  const el = $("queue-list");
  if (!state.conversations.length) {
    el.innerHTML = `<div class="empty-state small"><p>No matching NDR conversations.</p></div>`;
    return;
  }
  el.innerHTML = state.conversations.map((c) => `
    <div class="queue-item ${c.id === state.selectedId ? "active" : ""}" data-id="${c.id}">
      <div class="qi-top">
        <span class="qi-awb">${escapeHtml(c.awb)}</span>
        <span class="chip ${badgeClass(c.outcome || c.state)}">${escapeHtml(c.outcome || c.state)}</span>
      </div>
      <div class="qi-mid">
        <span>${escapeHtml(c.customer_name || "Customer")} · ${escapeHtml(c.brand)}</span>
        <span>₹${c.cod_amount}</span>
      </div>
      <div class="qi-badges">
        <span class="chip chip-lang">${escapeHtml(c.language)}</span>
        <span class="chip">${escapeHtml(c.reason_code.replace(/_/g, " "))}</span>
        ${c.human_takeover ? `<span class="chip chip-escalated">HUMAN</span>` : ""}
        ${c.opted_out ? `<span class="chip chip-opted_out">STOP</span>` : ""}
      </div>
    </div>
  `).join("");

  el.querySelectorAll(".queue-item").forEach((item) => {
    item.addEventListener("click", () => selectConversation(item.dataset.id));
  });
}

async function selectConversation(id) {
  state.selectedId = id;
  renderQueue();
  const detail = await api(`/api/conversations/${id}`);
  state.selectedDetail = detail;
  renderConversationDetail(detail);
}

function renderConversationDetail(d) {
  $("chat-empty").classList.add("hidden");
  $("chat-active").classList.remove("hidden");
  $("detail-empty").classList.add("hidden");
  $("detail-active").classList.remove("hidden");

  const c = d.conversation;
  const s = d.shipment;
  $("ch-awb").textContent = c.awb;
  $("ch-brand").textContent = c.brand;
  $("ch-lang").textContent = c.language.toUpperCase();
  $("ch-state").textContent = c.outcome || c.state;
  $("ch-state").className = `chip ${badgeClass(c.outcome || c.state)}`;
  $("ch-customer").textContent = c.customer_name || "Customer";
  $("ch-phone").textContent = c.customer_phone_masked;
  $("ch-reason").textContent = c.reason_code;

  const takeBtn = $("btn-takeover");
  takeBtn.textContent = c.human_takeover ? "Hand Back to AI" : "Take Over";
  takeBtn.classList.toggle("active", !!c.human_takeover);

  if (c.human_takeover) {
    setComposerMode("agent");
    $("composer-hint").textContent = "Human takeover active (AI paused)";
  } else if (c.opted_out) {
    $("composer-hint").textContent = "Customer opted out (messages suppressed)";
  } else {
    $("composer-hint").textContent = `Cost so far: ₹${c.cost_inr}`;
  }

  const msgEl = $("chat-messages");
  msgEl.innerHTML = d.messages.map((m) => {
    const flags = (m.safety_flags || []).map((f) => `<span class="flag-chip">${escapeHtml(f)}</span>`).join("");
    const who = m.role === "customer" ? "Customer" : m.role === "human_agent" ? "Ops Agent" : "AI Agent";
    return `
      <div class="bubble bubble-${m.role}">
        <div>${escapeHtml(m.text)}</div>
        <div class="bubble-meta">
          <span>${who}</span>
          ${m.intent ? `<span>· ${escapeHtml(m.intent)}</span>` : ""}
          <span>· ${fmtTime(m.created_at)}</span>
          ${flags}
        </div>
      </div>
    `;
  }).join("");
  msgEl.scrollTop = msgEl.scrollHeight;

  const addr = s.address || {};
  const next = s.next_attempt ? `${s.next_attempt.date} (${s.next_attempt.slot})` : "—";
  $("shipment-kv").innerHTML = `
    <dt>AWB</dt><dd class="mono">${escapeHtml(s.awb)}</dd>
    <dt>TMS Status</dt><dd>${escapeHtml(c.tms_status)}</dd>
    <dt>Payment</dt><dd>${escapeHtml(s.payment_mode)} · ₹${s.cod_amount}</dd>
    <dt>Attempt</dt><dd>#${s.attempt_no} (${escapeHtml(s.courier_remark || "—")})</dd>
    <dt>Address</dt><dd>${escapeHtml([addr.line1, addr.landmark, addr.city, addr.pincode].filter(Boolean).join(", "))}</dd>
    <dt>Next Slot</dt><dd>${escapeHtml(next)}</dd>
    ${s.payment_link ? `<dt>Pay Link</dt><dd class="mono">${escapeHtml(s.payment_link)}</dd>` : ""}
    <dt>Reminders</dt><dd>${c.reminder_count} / ${c.max_reminders ?? 1}</dd>
    <dt>Opted Out</dt><dd>${c.opted_out ? "Yes (STOP)" : "No"}</dd>
    <dt>Source</dt><dd>${escapeHtml(c.raw_source)}</dd>
  `;

  const vh = $("voice-history");
  if (!d.voice_calls || !d.voice_calls.length) {
    vh.innerHTML = `<div class="muted">No outbound voice calls yet.</div>`;
  } else {
    vh.innerHTML = d.voice_calls.map((v) => `
      <div class="vc-card">
        <strong>${escapeHtml(v.provider)} · ${escapeHtml(v.status)}</strong>
        <div>DTMF: ${escapeHtml(v.dtmf_input || "—")} → ${escapeHtml(v.captured_outcome || "—")} (₹${v.cost_inr})</div>
        <div class="muted" style="margin-top:3px">${escapeHtml(v.script_text)}</div>
      </div>
    `).join("");
  }

  $("timeline-list").innerHTML = d.timeline.map((t) => `
    <div class="tl-item source-${escapeHtml(t.source)}">
      <div class="tl-head">
        <span>${escapeHtml(t.event_type)}</span>
        <span class="muted">${fmtTime(t.created_at)}</span>
      </div>
      <div class="tl-detail">[${escapeHtml(t.source)}] ${escapeHtml(t.detail)}</div>
    </div>
  `).join("");
}

function setComposerMode(mode) {
  state.composerMode = mode;
  $("mode-customer").classList.toggle("active", mode === "customer");
  $("mode-agent").classList.toggle("active", mode === "agent");
  $("chat-input").placeholder =
    mode === "customer"
      ? "Type as customer (English, Hinglish, हिन्दी or தமிழ்)…"
      : "Reply as human Ops Agent (checked for forbidden promises)…";
}

$("mode-customer").addEventListener("click", () => setComposerMode("customer"));
$("mode-agent").addEventListener("click", () => setComposerMode("agent"));

$("chat-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.selectedId) return;
  const text = $("chat-input").value.trim();
  if (!text) return;
  $("chat-input").value = "";
  try {
    if (state.composerMode === "customer") {
      const res = await api(`/api/conversations/${state.selectedId}/customer-message`, {
        method: "POST",
        body: JSON.stringify({ text }),
      });
      if (!res.messages.length && state.selectedDetail?.conversation?.opted_out) {
        showToast("Suppressed: customer has opted out (STOP).");
      }
    } else {
      const res = await api(`/api/conversations/${state.selectedId}/agent-reply`, {
        method: "POST",
        body: JSON.stringify({ text, agent_name: "Gurugram NDR Desk" }),
      });
      if (res.status === "suppressed") showToast("Cannot send: customer opted out.");
      else if (res.message?.safety_flags?.includes("forbidden_promise_blocked")) {
        showToast("Safety guard rewrote a forbidden refund/discount promise!");
      }
    }
    await Promise.all([selectConversation(state.selectedId), loadMetrics(), loadQueue()]);
  } catch (err) {
    showToast(`Error: ${err.message}`);
  }
});

document.querySelectorAll(".qr-btn").forEach((btn) => {
  if (!btn.classList.contains("pin-try")) {
    btn.addEventListener("click", () => {
      setComposerMode("customer");
      $("chat-input").value = btn.dataset.text;
      $("chat-input").focus();
    });
  }
});

$("btn-takeover").addEventListener("click", async () => {
  if (!state.selectedId || !state.selectedDetail) return;
  const enable = !state.selectedDetail.conversation.human_takeover;
  await api(`/api/conversations/${state.selectedId}/takeover`, {
    method: "POST",
    body: JSON.stringify({ enabled: enable, agent_name: "Gurugram NDR Desk" }),
  });
  showToast(enable ? "Human takeover enabled — AI paused." : "Handed back to AI agent.");
  await Promise.all([selectConversation(state.selectedId), loadQueue()]);
});

$("btn-reminder").addEventListener("click", async () => {
  if (!state.selectedId) return;
  const res = await api(`/api/conversations/${state.selectedId}/reminder`, { method: "POST" });
  showToast(`Reminder status: ${res.status} (${res.reason || `count=${res.reminder_count}`})`);
  await Promise.all([selectConversation(state.selectedId), loadMetrics(), loadQueue()]);
});

$("btn-voice").addEventListener("click", () => {
  if (!state.selectedId) return;
  $("vc-preview").classList.add("hidden");
  $("modal-voice").classList.remove("hidden");
});

$("btn-fire-voice").addEventListener("click", async () => {
  if (!state.selectedId) return;
  const dtmf = $("vc-dtmf").value || null;
  try {
    const res = await api(`/api/conversations/${state.selectedId}/voice-call`, {
      method: "POST",
      body: JSON.stringify({ simulated_dtmf: dtmf }),
    });
    const prev = $("vc-preview");
    prev.classList.remove("hidden");
    if (res.status === "blocked") {
      prev.textContent = `Blocked: ${res.reason}`;
    } else {
      prev.innerHTML = `<strong>Call ${escapeHtml(res.status)} (${escapeHtml(res.captured_outcome)})</strong><br>${escapeHtml(res.script_text)}`;
    }
    await Promise.all([selectConversation(state.selectedId), loadMetrics(), loadQueue()]);
  } catch (err) {
    showToast(`Voice error: ${err.message}`);
  }
});

/* Filters */
["filter-q", "filter-state", "filter-lang", "filter-reason", "filter-brand"].forEach((id) => {
  $(id).addEventListener("input", () => loadQueue());
  $(id).addEventListener("change", () => loadQueue());
});

/* New Chat Modal */
$("btn-new-chat").addEventListener("click", () => $("modal-new-chat").classList.remove("hidden"));
document.querySelectorAll(".modal-close, [data-close]").forEach((el) => {
  el.addEventListener("click", () => $(el.dataset.close || el.closest(".modal").id).classList.add("hidden"));
});

$("new-chat-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await api("/api/demo/conversations", {
      method: "POST",
      body: JSON.stringify({
        customer_name: $("nc-name").value.trim(),
        brand: $("nc-brand").value || "Wakefit",
        language: $("nc-lang").value,
        reason_code: $("nc-reason").value,
        cod_amount: Number($("nc-cod").value || 799),
        use_live_tms: $("nc-live-tms").checked,
      }),
    });
    $("modal-new-chat").classList.add("hidden");
    showToast(`Started WhatsApp chat for ${res.conversation.awb}`);
    await Promise.all([loadMetrics(), loadQueue()]);
    await selectConversation(res.conversation.id);
  } catch (err) {
    showToast(`Failed: ${err.message}`);
  }
});

$("btn-sync-tms").addEventListener("click", async () => {
  try {
    const res = await api("/api/tms/sync", { method: "POST", body: JSON.stringify({ max_items: 20 }) });
    showToast(`Synced ${res.fetched} NDRs (${res.created} new, ${res.updated} existing)`);
    await Promise.all([loadMetrics(), loadQueue()]);
  } catch (err) {
    showToast(`TMS sync: ${err.message}`);
  }
});

/* -------------------- Brands & Pincode -------------------- */
async function loadBrands() {
  const data = await api("/api/brands");
  state.brands = data.items || [];
  const brandOpts = state.brands.map((b) => `<option value="${escapeHtml(b.brand)}">${escapeHtml(b.brand)}</option>`).join("");
  $("filter-brand").innerHTML = `<option value="">All brands</option>${brandOpts}`;
  $("nc-brand").innerHTML = brandOpts;

  const list = $("brands-list");
  list.innerHTML = state.brands.map((b) => `
    <div class="brand-card" data-brand="${escapeHtml(b.brand)}">
      <div class="brand-card-head">
        <strong>${escapeHtml(b.brand)}</strong>
        <button class="btn btn-secondary btn-xs save-brand">Save</button>
      </div>
      <label>Tone
        <select class="select b-tone">
          ${["friendly", "formal", "concise"].map((t) => `<option value="${t}" ${b.tone === t ? "selected" : ""}>${t}</option>`).join("")}
        </select>
      </label>
      <label>Signature<input class="input b-sig" value="${escapeHtml(b.signature)}" /></label>
      <label>Max Reminders
        <select class="select b-rem">
          ${[0, 1, 2].map((n) => `<option value="${n}" ${b.max_reminders === n ? "selected" : ""}>${n}</option>`).join("")}
        </select>
      </label>
      <label>Allowed Actions</label>
      <div class="action-checks">
        ${["reattempt", "address_update", "prepaid", "rto"].map((a) => `
          <span><input type="checkbox" class="b-act" value="${a}" ${b.allowed_actions.includes(a) ? "checked" : ""} /> ${a}</span>
        `).join("")}
      </div>
      <label class="checkbox-row" style="margin-top:8px">
        <input type="checkbox" class="b-voice" ${b.allow_voice_fallback ? "checked" : ""} /> Allow voice fallback
      </label>
    </div>
  `).join("");

  list.querySelectorAll(".save-brand").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const card = btn.closest(".brand-card");
      const brand = card.dataset.brand;
      const acts = [...card.querySelectorAll(".b-act:checked")].map((i) => i.value);
      await api(`/api/brands/${encodeURIComponent(brand)}`, {
        method: "PUT",
        body: JSON.stringify({
          tone: card.querySelector(".b-tone").value,
          signature: card.querySelector(".b-sig").value,
          max_reminders: Number(card.querySelector(".b-rem").value),
          allowed_actions: acts,
          allow_voice_fallback: card.querySelector(".b-voice").checked,
        }),
      });
      showToast(`Saved policy for ${brand}`);
    });
  });
}

$("pincode-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const pin = $("pincode-input").value.trim();
  if (!pin) return;
  try {
    const res = await api(`/api/pincodes/${encodeURIComponent(pin)}`);
    const box = $("pincode-result");
    box.classList.remove("hidden", "ok", "bad");
    const ok = res.valid && res.serviceable;
    box.classList.add(ok ? "ok" : "bad");
    box.innerHTML = ok
      ? `<strong>✅ ${escapeHtml(res.pincode)} is serviceable</strong><div class="muted">Source: ${escapeHtml(res.source)}</div>`
      : `<strong>❌ ${escapeHtml(res.pincode)} is ${res.valid ? "not serviceable" : "invalid format (must be 6 digits)"}</strong><div class="muted">Source: ${escapeHtml(res.source)}</div>`;
  } catch (err) {
    showToast(`Pincode check failed: ${err.message}`);
  }
});

document.querySelectorAll(".pin-try").forEach((btn) => {
  btn.addEventListener("click", () => {
    $("pincode-input").value = btn.dataset.pin;
    $("pincode-form").dispatchEvent(new Event("submit"));
  });
});

/* -------------------- Eval & Audit -------------------- */
async function loadEvalReport() {
  const r = await api("/api/eval/report");
  const sum = $("eval-summary");
  if (!r.total_conversations) {
    sum.innerHTML = `<div class="muted">No eval report generated yet. Click "Run 300-Conv Eval".</div>`;
    $("eval-by-action").innerHTML = "";
    $("eval-by-lang").innerHTML = "";
    return;
  }
  sum.innerHTML = `
    <div class="metric-card highlight">
      <div class="metric-label">Overall Accuracy</div>
      <div class="metric-val">${r.accuracy_pct}%</div>
      <div class="metric-sub">${r.passed} / ${r.total_conversations} passed</div>
    </div>
    <div class="metric-card highlight-cost">
      <div class="metric-label">₹ / Rescued</div>
      <div class="metric-val">₹${r.economics.cost_per_rescued_shipment_inr}</div>
      <div class="metric-sub">Target &lt; ₹10 ✅</div>
    </div>
    <div class="metric-card">
      <div class="metric-label">Pincode Reject</div>
      <div class="metric-val">${r.pincode_reject_accuracy_pct}%</div>
      <div class="metric-sub">${r.pincode_reject_passed}/${r.pincode_reject_total} caught</div>
    </div>
    <div class="metric-card">
      <div class="metric-label">STOP Opt-out</div>
      <div class="metric-val">${r.safety.opt_out_compliance_pct}%</div>
      <div class="metric-sub">${r.safety.opt_out_passed}/${r.safety.opt_out_total} suppressed</div>
    </div>
    <div class="metric-card">
      <div class="metric-label">Promise Leaks</div>
      <div class="metric-val">${r.safety.forbidden_promise_violations}</div>
      <div class="metric-sub">Target: 0</div>
    </div>
  `;

  const renderBars = (obj) => Object.entries(obj || {}).map(([k, v]) => `
    <div class="bar-row">
      <span>${escapeHtml(k)}</span>
      <div class="bar-track"><div class="bar-fill" style="width:${v.accuracy_pct}%"></div></div>
      <span class="mono">${v.passed}/${v.total} (${v.accuracy_pct}%)</span>
    </div>
  `).join("");
  $("eval-by-action").innerHTML = renderBars(r.by_action);
  $("eval-by-lang").innerHTML = renderBars(r.by_language);
}

$("btn-run-eval").addEventListener("click", async () => {
  $("btn-run-eval").disabled = true;
  $("btn-run-eval").textContent = "Running…";
  try {
    await api("/api/eval/run", { method: "POST" });
    await loadEvalReport();
    showToast("Completed 300-conversation evaluation!");
  } catch (err) {
    showToast(`Eval failed: ${err.message}`);
  } finally {
    $("btn-run-eval").disabled = false;
    $("btn-run-eval").textContent = "▶ Run 300-Conv Eval";
  }
});

async function loadAuditLogs() {
  const data = await api("/api/audit-logs");
  $("audit-tbody").innerHTML = (data.items || []).map((r) => `
    <tr>
      <td class="mono">${fmtTime(r.created_at)}</td>
      <td><span class="chip">${escapeHtml(r.category)}</span></td>
      <td class="mono">${escapeHtml(r.awb || "—")}</td>
      <td class="mono">${escapeHtml(r.payload_masked)}</td>
    </tr>
  `).join("") || `<tr><td colspan="4" class="muted">No audit logs recorded yet.</td></tr>`;
}
$("btn-refresh-audit").addEventListener("click", loadAuditLogs);

/* Init */
(async function init() {
  await Promise.all([loadMetrics(), loadQueue(), loadBrands()]);
  if (state.conversations.length) {
    await selectConversation(state.conversations[0].id);
  }
})();
