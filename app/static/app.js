(() => {
  const STAGES = [
    { key: "input", num: "01", label: "Input", ai: false },
    { key: "clean", num: "02", label: "Clean", ai: false },
    { key: "plan", num: "03", label: "Plan", ai: true },
    { key: "context", num: "04", label: "Context", ai: false },
    { key: "decide", num: "05", label: "Decide", ai: true },
    { key: "approval", num: "06", label: "Approve", ai: false },
    { key: "act", num: "07", label: "Act", ai: false },
    { key: "log", num: "08", label: "Log", ai: false },
  ];

  const state = {
    view: "overview",
    summary: null,
    domains: [],
    samples: [],
    selectedDomainId: "billing",
    activeItem: null,
    lastVerify: null,
  };

  const mainEl = () => document.getElementById("main-content");

  function esc(v) {
    return String(v ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function toast(msg, kind = "ok") {
    const root = document.getElementById("toast-root");
    const div = document.createElement("div");
    div.className = `toast ${kind}`;
    div.textContent = msg;
    root.appendChild(div);
    setTimeout(() => div.remove(), 3600);
  }

  async function api(url, opts = {}) {
    const headers = { ...(opts.headers || {}) };
    if (opts.body && typeof opts.body !== "string") {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(url, { ...opts, headers });
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = text; }
    if (!res.ok) {
      const detail = data?.detail?.message || (typeof data?.detail === "string" ? data.detail : "") || `HTTP ${res.status}`;
      throw new Error(detail);
    }
    return { data, headers: res.headers };
  }

  function statusBadge(status) {
    const s = String(status || "").toLowerCase();
    const cls = ["completed", "succeeded", "approved", "auto_approved", "modified_and_approved"].includes(s) ? "ok"
      : ["awaiting_approval", "requires_capture", "partially_refunded", "pending", "requires_action"].includes(s) ? "warn"
      : ["failed", "error", "rejected", "action_failed", "llm_not_configured", "canceled"].includes(s) ? "err"
      : ["running", "requires_payment_method", "refunded"].includes(s) ? "cyan"
      : "muted";
    return `<span class="badge ${cls}">${esc(status || "—")}</span>`;
  }

  function priorityBadge(p) {
    const cls = p === "P1" ? "err" : p === "P2" ? "warn" : p === "P3" ? "info" : "muted";
    return p ? `<span class="badge ${cls}">${esc(p)}</span>` : `<span class="dim">—</span>`;
  }

  function formatTs(ts) {
    if (!ts) return "—";
    return String(ts).replace("T", " ").replace("Z", " UTC");
  }

  async function refreshChrome() {
    try {
      const [{ data: sum }, { data: doms }] = await Promise.all([
        api("/api/dashboard/summary"),
        api("/api/domains"),
      ]);
      state.summary = sum;
      state.domains = doms;

      document.getElementById("nav-runs-count").textContent = sum.triage_total;
      const aprBadge = document.getElementById("nav-approvals-count");
      aprBadge.textContent = sum.pending_approvals;
      aprBadge.classList.toggle("hidden", sum.pending_approvals === 0);

      const foot = document.getElementById("sidebar-llm-status");
      if (sum.llm_configured) {
        foot.innerHTML = `<span class="dot ok"></span><strong>LLM Ready</strong><div class="dim mt-1">${esc(sum.llm_provider)} · ${esc(sum.llm_model)}</div>`;
      } else {
        foot.innerHTML = `<span class="dot warn"></span><strong>LLM Key Missing</strong><div class="dim mt-1"><a href="#" data-go="settings">Configure API key →</a></div>`;
        foot.querySelector("[data-go='settings']")?.addEventListener("click", (e) => {
          e.preventDefault();
          switchView("settings");
        });
      }
    } catch (err) {
      toast(`Failed to load summary: ${err.message}`, "err");
    }
  }

  function switchView(view) {
    state.view = view;
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === view);
    });
    renderView();
  }

  async function renderView() {
    await refreshChrome();
    switch (state.view) {
      case "overview": return renderOverview();
      case "runs": return renderRuns();
      case "approvals": return renderApprovals();
      case "domains": return renderDomains();
      case "gateway": return renderGateway();
      case "ledger": return renderLedger();
      case "webhooks": return renderWebhooks();
      case "audit": return renderAudit();
      case "settings": return renderSettings();
    }
  }

  function renderPipelineStrip(item = null) {
    const order = STAGES.map((s) => s.key);
    const curIdx = item ? order.indexOf(item.current_stage) : -1;
    const timings = item?.stage_timings || {};
    return `
      <div class="pipeline-strip">
        ${STAGES.map((s, idx) => {
          let cls = "stage-node";
          if (s.ai) cls += " ai";
          if (item) {
            if (["error", "llm_not_configured", "action_failed"].includes(item.status) && idx === curIdx) cls += " err";
            else if (item.status === "awaiting_approval" && s.key === "approval") cls += " active";
            else if (item.status === "completed" || item.status === "rejected" || idx < curIdx || (idx === curIdx && item.current_stage === "log")) cls += " done";
            else if (idx === curIdx) cls += " active";
          }
          const ms = timings[s.key] !== undefined ? `${timings[s.key]}ms` : (s.ai ? "AI-first" : "auto");
          return `<div class="${cls}"><div class="stage-num">${s.num}</div><div class="stage-name">${s.label}</div><div class="stage-ms">${esc(ms)}</div></div>`;
        }).join("")}
      </div>
    `;
  }

  // ---------- 1. OVERVIEW & SUBMIT ----------
  async function renderOverview() {
    const { data: samples } = await api("/api/triage/samples");
    state.samples = samples;
    const { data: gwOv } = await api("/api/gateway/overview");
    const s = state.summary;

    const llmBanner = !s.llm_configured ? `
      <div class="banner warn">
        <div><strong>AI-First Mode:</strong> No LLM API key configured yet. <code>Input</code> &amp; <code>Clean</code> work immediately, and <code>Plan</code> / <code>Decide</code> require your Gemini, OpenAI, Anthropic, or compatible API key.</div>
        <button class="btn btn-primary btn-sm" id="btn-go-settings">Configure API Key</button>
      </div>
    ` : `
      <div class="banner ok">
        <div><strong>AI Engine Connected:</strong> Using <code>${esc(s.llm_provider)}</code> / <code>${esc(s.llm_model)}</code>. All 8 pipeline stages execute live.</div>
        <span class="badge ok">${esc(s.llm_tokens_total)} tokens logged</span>
      </div>
    `;

    const domainOpts = state.domains.map((d) => `<option value="${esc(d.id)}">${esc(d.name)}</option>`).join("");
    const sampleChips = samples.map((sp, i) => `<button type="button" class="chip" data-sample="${i}">${esc(sp.label)}</button>`).join("");
    const volText = gwOv.volumes.length
      ? gwOv.volumes.map((v) => `${v.currency}: ${v.captured_display}`).join(" · ")
      : "No captured volume";

    mainEl().innerHTML = `
      <div class="page-header">
        <div>
          <h1>Automation Triage Agent</h1>
          <p>Input → Clean → Plan (AI) → Check Context → Decide (AI + Policy) → Human Approval → Act → Log</p>
        </div>
        <div class="flex-gap">
          <button class="btn btn-cyan btn-sm" id="btn-quick-gw">Open Payment Gateway</button>
          <button class="btn btn-sm" id="btn-refresh-ov">Refresh</button>
        </div>
      </div>

      ${llmBanner}
      ${renderPipelineStrip()}

      <div class="kpi-grid">
        <div class="kpi-card"><div class="kpi-label">Triage Items</div><div class="kpi-val">${s.triage_total}</div><div class="kpi-sub">${s.domains_count} active domains</div></div>
        <div class="kpi-card"><div class="kpi-label">Awaiting Approval</div><div class="kpi-val" style="color:${s.pending_approvals ? 'var(--amber)' : 'inherit'}">${s.pending_approvals}</div><div class="kpi-sub">Stage 6 human gate</div></div>
        <div class="kpi-card"><div class="kpi-label">Gateway Payments</div><div class="kpi-val">${s.payments_total}</div><div class="kpi-sub">${esc(volText)}</div></div>
        <div class="kpi-card"><div class="kpi-label">Ledger Integrity</div><div class="kpi-val" style="color:${gwOv.ledger_balanced ? 'var(--emerald)' : 'var(--rose)'}">${gwOv.ledger_balanced ? "Balanced" : "Drift!"}</div><div class="kpi-sub">Double-entry invariant</div></div>
        <div class="kpi-card"><div class="kpi-label">Audit Chain Entries</div><div class="kpi-val">${s.audit_count}</div><div class="kpi-sub">SHA-256 tamper-evident</div></div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Submit Item into Triage Pipeline</h3>
          <span class="dim">Load a realistic sample scenario (links to seeded sandbox payments):</span>
        </div>
        <div class="chip-row">${sampleChips}</div>
        <form id="triage-submit-form">
          <div class="grid-3">
            <div class="form-row">
              <label>Domain</label>
              <select id="ts-domain">${domainOpts}</select>
            </div>
            <div class="form-row">
              <label>Source Channel</label>
              <select id="ts-source">
                <option value="email">Email</option>
                <option value="support_form">Support Form</option>
                <option value="chat">Live Chat</option>
                <option value="payment_event">Payment Event</option>
                <option value="api">API / Webhook</option>
              </select>
            </div>
            <div class="form-row">
              <label>Linked Payment Intent ID (optional)</label>
              <input id="ts-tx" placeholder="e.g. pi_dup1001b" />
            </div>
          </div>
          <div class="grid-2">
            <div class="form-row">
              <label>Sender Email</label>
              <input id="ts-email" placeholder="aria.sharma@acme.example" />
            </div>
            <div class="form-row">
              <label>Customer ID (optional)</label>
              <input id="ts-cus" placeholder="e.g. cus_aria" />
            </div>
          </div>
          <div class="form-row">
            <label>Subject</label>
            <input id="ts-subject" placeholder="Short summary of the incoming request or alert" required />
          </div>
          <div class="form-row">
            <label>Raw Input Body (HTML tags, card numbers, CVVs &amp; API keys are auto-cleaned/redacted in Stage 2)</label>
            <textarea id="ts-body" placeholder="Paste raw ticket, dispute email, fraud alert, or webhook message..." required></textarea>
          </div>
          <div class="flex-gap">
            <button type="submit" class="btn btn-primary" id="ts-submit-btn">Run 8-Stage Triage Pipeline</button>
            <span class="dim" id="ts-status-note"></span>
          </div>
        </form>
      </div>
    `;

    document.getElementById("btn-go-settings")?.addEventListener("click", () => switchView("settings"));
    document.getElementById("btn-quick-gw")?.addEventListener("click", () => switchView("gateway"));
    document.getElementById("btn-refresh-ov")?.addEventListener("click", renderOverview);

    document.querySelectorAll("[data-sample]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sp = samples[Number(btn.dataset.sample)];
        document.getElementById("ts-domain").value = sp.domain_id;
        document.getElementById("ts-source").value = sp.source;
        document.getElementById("ts-email").value = sp.sender_email;
        document.getElementById("ts-cus").value = sp.customer_id;
        document.getElementById("ts-tx").value = sp.transaction_id;
        document.getElementById("ts-subject").value = sp.subject;
        document.getElementById("ts-body").value = sp.body;
        toast(`Loaded sample: ${sp.label}`);
      });
    });

    document.getElementById("triage-submit-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = document.getElementById("ts-submit-btn");
      const note = document.getElementById("ts-status-note");
      btn.disabled = true;
      btn.textContent = "Running pipeline...";
      note.textContent = "Executing Input → Clean → Plan (AI) → Context → Decide (AI)...";
      try {
        const { data: item } = await api("/api/triage/items", {
          method: "POST",
          body: {
            domain_id: document.getElementById("ts-domain").value,
            source: document.getElementById("ts-source").value,
            sender_email: document.getElementById("ts-email").value.trim(),
            customer_id: document.getElementById("ts-cus").value.trim(),
            transaction_id: document.getElementById("ts-tx").value.trim(),
            subject: document.getElementById("ts-subject").value.trim(),
            body: document.getElementById("ts-body").value,
          },
        });
        toast(`Pipeline reached '${item.status}' at stage '${item.current_stage}'`, item.status === "error" || item.status === "llm_not_configured" ? "err" : "ok");
        await refreshChrome();
        openItemDrawer(item.id);
      } catch (err) {
        toast(err.message, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = "Run 8-Stage Triage Pipeline";
        note.textContent = "";
      }
    });
  }

  // ---------- 2. TRIAGE RUNS ----------
  async function renderRuns(filterStatus = "", filterDomain = "", q = "") {
    const params = new URLSearchParams();
    if (filterStatus) params.set("status", filterStatus);
    if (filterDomain) params.set("domain_id", filterDomain);
    if (q) params.set("q", q);
    const { data: items } = await api(`/api/triage/items?${params.toString()}`);

    mainEl().innerHTML = `
      <div class="page-header">
        <div>
          <h1>Triage Runs</h1>
          <p>Inspect every stage output, PII redactions, context lookups, AI reasoning, approvals, and audit hashes.</p>
        </div>
        <button class="btn btn-primary btn-sm" id="runs-new">+ Submit New Item</button>
      </div>
      <div class="card">
        <div class="flex-gap" style="margin-bottom:14px;">
          <input id="runs-q" placeholder="Search subject, ID, email, category..." value="${esc(q)}" style="max-width:280px;" />
          <select id="runs-status" style="max-width:190px;">
            <option value="">All statuses</option>
            ${["awaiting_approval", "completed", "rejected", "llm_not_configured", "error", "action_failed"].map((st) => `<option value="${st}" ${st === filterStatus ? "selected" : ""}>${st}</option>`).join("")}
          </select>
          <select id="runs-domain" style="max-width:190px;">
            <option value="">All domains</option>
            ${state.domains.map((d) => `<option value="${esc(d.id)}" ${d.id === filterDomain ? "selected" : ""}>${esc(d.name)}</option>`).join("")}
          </select>
          <button class="btn btn-sm" id="runs-filter-btn">Filter</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>ID / Domain</th><th>Subject / Sender</th><th>Priority</th><th>Category</th><th>Risk / Conf</th><th>Stage</th><th>Status</th><th>Tokens</th></tr>
            </thead>
            <tbody>
              ${items.length ? items.map((it) => `
                <tr class="clickable" data-open-item="${esc(it.id)}">
                  <td><code class="mono">${esc(it.id)}</code><div class="dim">${esc(it.domain_id)}</div></td>
                  <td><strong>${esc(it.subject || "(no subject)")}</strong><div class="dim">${esc(it.sender_email || it.source)}</div></td>
                  <td>${priorityBadge(it.priority)}</td>
                  <td>${esc(it.category || "—")}</td>
                  <td>${it.risk_score != null ? `${esc(it.risk_score)}/100` : "—"}<div class="dim">${it.confidence != null ? `conf ${(it.confidence * 100).toFixed(0)}%` : ""}</div></td>
                  <td><span class="badge muted">${esc(it.current_stage)}</span></td>
                  <td>${statusBadge(it.status)}</td>
                  <td class="mono dim">${esc(it.llm_tokens_total)}</td>
                </tr>
              `).join("") : `<tr><td colspan="8" class="muted" style="text-align:center;padding:28px;">No triage runs yet. Submit an item from Overview &amp; Submit!</td></tr>`}
            </tbody>
          </table>
        </div>
      </div>
    `;
    document.getElementById("runs-new").addEventListener("click", () => switchView("overview"));
    document.getElementById("runs-filter-btn").addEventListener("click", () => {
      renderRuns(
        document.getElementById("runs-status").value,
        document.getElementById("runs-domain").value,
        document.getElementById("runs-q").value,
      );
    });
    document.querySelectorAll("[data-open-item]").forEach((tr) => {
      tr.addEventListener("click", () => openItemDrawer(tr.dataset.openItem));
    });
  }

  // ---------- 3. APPROVAL QUEUE ----------
  async function renderApprovals() {
    const { data: items } = await api("/api/triage/approvals/pending");
    mainEl().innerHTML = `
      <div class="page-header">
        <div>
          <h1>Human Approval Queue</h1>
          <p>Stage 6 gatekeeper: review AI recommendations, verify policy reasons, modify parameters, approve, or reject.</p>
        </div>
      </div>
      ${items.length === 0 ? `<div class="card"><div class="muted" style="text-align:center;padding:30px;">Queue is clear — no triage actions waiting for human sign-off.</div></div>` : items.map((it) => {
        const dec = it.decide_output || {};
        const act = dec.recommended_action || {};
        return `
          <div class="card">
            <div class="card-header">
              <div>
                <div class="flex-gap">${priorityBadge(it.priority)} <span class="badge warn">awaiting_approval</span> <code class="mono dim">${esc(it.id)}</code> <span class="dim">${esc(it.domain_id)}</span></div>
                <h3 class="card-title mt-1">${esc(it.subject)}</h3>
              </div>
              <button class="btn btn-sm" data-open-item="${esc(it.id)}">Inspect Full 8-Stage Trace</button>
            </div>
            <div class="grid-2">
              <div>
                <div class="dim">AI Rationale (risk ${esc(dec.risk_score)}/100 · conf ${((dec.confidence || 0) * 100).toFixed(0)}%)</div>
                <p style="margin:6px 0 10px;">${esc(dec.rationale)}</p>
                <div class="dim">Why Human Approval Was Required</div>
                <ul style="margin:6px 0;padding-left:18px;color:#fcd34d;font-size:12px;">
                  ${(dec.approval_reasons || []).map((r) => `<li>${esc(r)}</li>`).join("")}
                </ul>
              </div>
              <div>
                <div class="dim">Proposed Action: <code class="mono">${esc(act.type)}</code></div>
                <pre class="json-view mt-1">${esc(JSON.stringify(act.parameters || {}, null, 2))}</pre>
                <div class="flex-gap mt-2">
                  <button class="btn btn-success btn-sm" data-quick-approve="${esc(it.id)}">Approve &amp; Execute</button>
                  <button class="btn btn-sm" data-open-item="${esc(it.id)}">Modify &amp; Approve</button>
                  <button class="btn btn-danger btn-sm" data-quick-reject="${esc(it.id)}">Reject</button>
                </div>
              </div>
            </div>
          </div>
        `;
      }).join("")}
    `;

    document.querySelectorAll("[data-open-item]").forEach((b) => {
      b.addEventListener("click", () => openItemDrawer(b.dataset.openItem));
    });
    document.querySelectorAll("[data-quick-approve]").forEach((b) => {
      b.addEventListener("click", async () => {
        try {
          await api(`/api/triage/items/${b.dataset.quickApprove}/approve`, {
            method: "POST",
            body: { decision: "approve", reviewer: "operator", note: "Approved from Approval Queue" },
          });
          toast("Approved and executed action!");
          renderApprovals();
        } catch (err) {
          toast(err.message, "err");
        }
      });
    });
    document.querySelectorAll("[data-quick-reject]").forEach((b) => {
      b.addEventListener("click", async () => {
        const note = prompt("Reason for rejecting this recommendation:", "Policy override by reviewer");
        if (note === null) return;
        try {
          await api(`/api/triage/items/${b.dataset.quickReject}/approve`, {
            method: "POST",
            body: { decision: "reject", reviewer: "operator", note },
          });
          toast("Recommendation rejected and logged.");
          renderApprovals();
        } catch (err) {
          toast(err.message, "err");
        }
      });
    });
  }

  // ---------- 8-STAGE INSPECTOR DRAWER ----------
  async function openItemDrawer(itemId) {
    const { data: it } = await api(`/api/triage/items/${itemId}`);
    state.activeItem = it;
    const root = document.getElementById("drawer-root");
    const cl = it.clean_output;
    const pl = it.plan_output;
    const cx = it.context_output;
    const dc = it.decide_output;
    const ap = it.approval_output;
    const ac = it.act_output;

    const approvalControls = it.status === "awaiting_approval" && dc ? `
      <div class="card" style="border-color:rgba(245,158,11,0.55);background:rgba(245,158,11,0.06);">
        <h3 class="card-title">Stage 6 — Human Approval Decision</h3>
        <p class="dim mt-1">Review, optionally modify the action JSON below, approve to execute Stage 7 (Act), or reject.</p>
        <div class="grid-2 mt-2">
          <div class="form-row"><label>Reviewer Name</label><input id="apr-reviewer" value="operator" /></div>
          <div class="form-row"><label>Action Type (if modifying)</label><input id="apr-type" value="${esc(dc.recommended_action.type)}" /></div>
        </div>
        <div class="form-row">
          <label>Action Parameters JSON</label>
          <textarea id="apr-params" class="code-box">${esc(JSON.stringify(dc.recommended_action.parameters || {}, null, 2))}</textarea>
        </div>
        <div class="form-row"><label>Reviewer Note</label><input id="apr-note" placeholder="Optional rationale or audit note" /></div>
        <div class="flex-gap">
          <button class="btn btn-success btn-sm" id="btn-apr-ok">Approve As-Is</button>
          <button class="btn btn-primary btn-sm" id="btn-apr-mod">Modify &amp; Approve</button>
          <button class="btn btn-danger btn-sm" id="btn-apr-rej">Reject</button>
        </div>
      </div>
    ` : "";

    root.innerHTML = `
      <div class="drawer-backdrop" id="drawer-bg">
        <div class="drawer">
          <div class="card-header">
            <div>
              <div class="flex-gap">${statusBadge(it.status)} ${priorityBadge(it.priority)} <code class="mono dim">${esc(it.id)}</code> <span class="badge muted">${esc(it.domain_id)}</span></div>
              <h2 style="margin:8px 0 0;font-size:19px;">${esc(it.subject || "(no subject)")}</h2>
            </div>
            <div class="flex-gap">
              <button class="btn btn-sm" id="btn-drawer-rerun-plan">Re-run from Plan</button>
              <button class="btn btn-sm" id="btn-drawer-close">Close</button>
            </div>
          </div>

          ${it.error_message ? `<div class="banner err" style="display:block;"><strong>Stage Error (${esc(it.current_stage)}):</strong> ${esc(it.error_message)} ${it.status === "llm_not_configured" ? '<br/><a href="#" id="err-goto-settings">Open AI Settings to configure your API key →</a>' : ""}</div>` : ""}

          ${renderPipelineStrip(it)}
          ${approvalControls}

          <div class="card">
            <h3 class="card-title">01 Input &amp; 02 Clean</h3>
            <div class="grid-2 mt-2">
              <div><div class="dim">Raw Body</div><pre class="json-view mt-1">${esc(it.raw_input?.body || "")}</pre></div>
              <div><div class="dim">Cleaned &amp; Redacted (${cl ? cl.redaction_count : 0} redaction(s))</div><pre class="json-view mt-1">${esc(cl?.clean_body || "—")}</pre></div>
            </div>
            ${cl ? `<div class="mt-2 dim">Extracted Entities:</div><pre class="json-view mt-1">${esc(JSON.stringify({ entities: cl.entities, redactions: cl.redactions, fingerprint: cl.content_fingerprint }, null, 2))}</pre>` : ""}
          </div>

          <div class="card">
            <h3 class="card-title">03 Plan (AI-first)</h3>
            ${pl ? `
              <p>${esc(pl.summary)}</p>
              <div class="flex-gap dim">Suspected category: <span class="badge info">${esc(pl.suspected_category)}</span> · Model: <code>${esc(pl.llm_meta?.model || "")}</code> · Latency: ${esc(pl.llm_meta?.latency_ms || 0)}ms</div>
              <pre class="json-view mt-2">${esc(JSON.stringify({ steps: pl.steps, context_lookups: pl.context_lookups, risk_hypotheses: pl.risk_hypotheses }, null, 2))}</pre>
            ` : `<div class="dim mt-1">Not completed yet.</div>`}
          </div>

          <div class="card">
            <h3 class="card-title">04 Check Context</h3>
            ${cx ? `
              <div class="flex-gap">
                <span class="badge cyan">${cx.metrics.transactions_found} payment(s)</span>
                <span class="badge muted">${cx.metrics.customers_found} customer(s)</span>
                <span class="badge ${cx.metrics.customer_refund_count >= 2 ? 'warn' : 'muted'}">prior refunds: ${cx.metrics.customer_refund_count}</span>
                <span class="badge muted">${cx.kb_articles.length} KB hit(s)</span>
                ${cx.metrics.has_duplicate_ticket ? `<span class="badge err">Duplicate ticket detected</span>` : ""}
              </div>
              <pre class="json-view mt-2">${esc(JSON.stringify({ metrics: cx.metrics, transactions: cx.transactions.map(t => ({ id: t.id, status: t.status, amount: t.amount_display, refundable_minor: t.amount_refundable_minor, risk_score: t.risk_score })), kb_articles: cx.kb_articles.map(k => k.title), similar_tickets: cx.similar_tickets }, null, 2))}</pre>
            ` : `<div class="dim mt-1">Not completed yet.</div>`}
          </div>

          <div class="card">
            <h3 class="card-title">05 Decide (AI-first + Guardrail Overlay)</h3>
            ${dc ? `
              <div class="flex-gap">
                ${priorityBadge(dc.priority)}
                <span class="badge info">${esc(dc.category)}</span>
                <span class="badge ${dc.risk_score >= 60 ? 'err' : dc.risk_score >= 30 ? 'warn' : 'ok'}">risk ${esc(dc.risk_score)}/100</span>
                <span class="badge muted">confidence ${(dc.confidence * 100).toFixed(0)}%</span>
                <span class="badge ${dc.approval_required ? 'warn' : 'ok'}">${dc.approval_required ? 'Human Approval Required' : 'Auto-Approve Eligible'}</span>
              </div>
              <p class="mt-2">${esc(dc.rationale)}</p>
              ${(dc.guardrail_warnings || []).length ? `<div class="banner err" style="display:block;"><strong>Guardrail Warnings:</strong> ${dc.guardrail_warnings.map(esc).join(" · ")}</div>` : ""}
              ${(dc.approval_reasons || []).length ? `<div class="dim">Approval reasons: ${dc.approval_reasons.map(esc).join(" | ")}</div>` : ""}
              <div class="grid-2 mt-2">
                <div><div class="dim">Recommended Action</div><pre class="json-view mt-1">${esc(JSON.stringify(dc.recommended_action, null, 2))}</pre></div>
                <div><div class="dim">Customer Reply Draft</div><pre class="json-view mt-1">${esc(dc.customer_reply_draft || "—")}</pre></div>
              </div>
            ` : `<div class="dim mt-1">Not completed yet.</div>`}
          </div>

          <div class="card">
            <h3 class="card-title">06 Approval &amp; 07 Act</h3>
            <div class="grid-2 mt-2">
              <div><div class="dim">Approval Record</div><pre class="json-view mt-1">${esc(JSON.stringify(ap || {}, null, 2))}</pre></div>
              <div><div class="dim">Action Result</div><pre class="json-view mt-1">${esc(JSON.stringify(ac || {}, null, 2))}</pre></div>
            </div>
            ${ac?.details?.checkout_url ? `<div class="mt-2"><a class="btn btn-cyan btn-sm" href="${esc(ac.details.checkout_url)}" target="_blank">Open Created Hosted Checkout Link ↗</a></div>` : ""}
          </div>

          <div class="card">
            <h3 class="card-title">08 Immutable Hash-Chained Audit Trail</h3>
            <div class="table-wrap mt-2">
              <table>
                <thead><tr><th>Seq</th><th>Stage</th><th>Event</th><th>Actor</th><th>Hash (prefix)</th></tr></thead>
                <tbody>
                  ${(it.audit_trail || []).map((a) => `
                    <tr>
                      <td class="mono">${esc(a.seq)}</td>
                      <td><span class="badge muted">${esc(a.stage)}</span></td>
                      <td>${esc(a.event_type)}</td>
                      <td class="dim">${esc(a.actor)}</td>
                      <td class="mono dim">${esc(String(a.entry_hash).slice(0, 14))}…</td>
                    </tr>
                  `).join("")}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    `;

    const close = () => { root.innerHTML = ""; state.activeItem = null; };
    document.getElementById("btn-drawer-close").addEventListener("click", close);
    document.getElementById("drawer-bg").addEventListener("click", (e) => { if (e.target.id === "drawer-bg") close(); });
    document.getElementById("err-goto-settings")?.addEventListener("click", (e) => {
      e.preventDefault(); close(); switchView("settings");
    });

    document.getElementById("btn-drawer-rerun-plan").addEventListener("click", async () => {
      const guidance = prompt("Optional guidance note for the AI re-run:", "") ?? "";
      try {
        await api(`/api/triage/items/${it.id}/rerun`, { method: "POST", body: { from_stage: "plan", guidance } });
        toast("Re-run complete!");
        await refreshChrome();
        openItemDrawer(it.id);
      } catch (err) { toast(err.message, "err"); }
    });

    const handleDecision = async (mode) => {
      try {
        const body = {
          decision: mode,
          reviewer: document.getElementById("apr-reviewer").value.trim() || "operator",
          note: document.getElementById("apr-note").value.trim(),
        };
        if (mode === "modify_approve") {
          body.modified_action = {
            type: document.getElementById("apr-type").value.trim(),
            parameters: JSON.parse(document.getElementById("apr-params").value || "{}"),
          };
        }
        await api(`/api/triage/items/${it.id}/approve`, { method: "POST", body });
        toast(`Decision '${mode}' recorded!`);
        await refreshChrome();
        openItemDrawer(it.id);
      } catch (err) { toast(err.message, "err"); }
    };
    document.getElementById("btn-apr-ok")?.addEventListener("click", () => handleDecision("approve"));
    document.getElementById("btn-apr-mod")?.addEventListener("click", () => handleDecision("modify_approve"));
    document.getElementById("btn-apr-rej")?.addEventListener("click", () => handleDecision("reject"));
  }

  // ---------- 4. DOMAINS & RULES ----------
  async function renderDomains() {
    const selected = state.domains.find((d) => d.id === state.selectedDomainId) || state.domains[0];
    if (selected) state.selectedDomainId = selected.id;

    mainEl().innerHTML = `
      <div class="page-header">
        <div>
          <h1>Configurable Domains, Rules &amp; KB</h1>
          <p>Multi-domain triage engine: define categories, allowed actions, AI instructions, hard policy rules, and SOP articles.</p>
        </div>
        <button class="btn btn-primary btn-sm" id="btn-new-domain">+ New Domain</button>
      </div>
      <div class="tabs">
        ${state.domains.map((d) => `<button class="tab-btn ${selected && d.id === selected.id ? "active" : ""}" data-sel-dom="${esc(d.id)}">${esc(d.name)}</button>`).join("")}
      </div>
      ${selected ? `
        <div class="grid-2">
          <div class="card">
            <h3 class="card-title">Domain Policy &amp; AI Instructions</h3>
            <div class="form-row mt-2"><label>Categories (comma-separated)</label><input id="dom-cats" value="${esc(selected.categories.join(", "))}" /></div>
            <div class="form-row"><label>Allowed Actions (comma-separated)</label><input id="dom-acts" value="${esc(selected.allowed_actions.join(", "))}" /></div>
            <div class="form-row"><label>System Instructions for Plan &amp; Decide</label><textarea id="dom-inst">${esc(selected.system_instructions)}</textarea></div>
            <div class="grid-2">
              <div class="form-row"><label>Auto-Approve Enabled</label><select id="dom-auto"><option value="false" ${!selected.policy.auto_approve_enabled ? "selected" : ""}>Disabled (always human)</option><option value="true" ${selected.policy.auto_approve_enabled ? "selected" : ""}>Enabled (low-risk only)</option></select></div>
              <div class="form-row"><label>Min Auto Confidence (0-1)</label><input id="dom-conf" type="number" step="0.01" value="${esc(selected.policy.min_auto_confidence)}" /></div>
            </div>
            <div class="grid-2">
              <div class="form-row"><label>Max Auto Risk Score (0-100)</label><input id="dom-risk" type="number" value="${esc(selected.policy.max_auto_risk_score)}" /></div>
              <div class="form-row"><label>Max Auto Refund (minor units)</label><input id="dom-reflim" type="number" value="${esc(selected.policy.max_auto_refund_minor || 0)}" /></div>
            </div>
            <div class="flex-gap">
              <button class="btn btn-primary btn-sm" id="btn-save-dom">Save Domain</button>
              <button class="btn btn-danger btn-sm" id="btn-del-dom">Delete Domain</button>
            </div>
          </div>

          <div>
            <div class="card">
              <div class="card-header"><h3 class="card-title">Deterministic Guardrail Rules (${selected.rules.length})</h3><button class="btn btn-sm" id="btn-add-rule">+ Add Rule</button></div>
              ${selected.rules.map((r) => `
                <div style="border:1px solid var(--border);border-radius:8px;padding:10px;margin-bottom:8px;">
                  <div class="flex-gap" style="justify-content:space-between;">
                    <strong>${esc(r.name)}</strong>
                    <button class="btn btn-danger btn-sm" data-del-rule="${esc(r.id)}">Remove</button>
                  </div>
                  <div class="dim mt-1">${esc(r.description)}</div>
                  <code class="mono dim">IF ${esc(JSON.stringify(r.conditions))} → ${esc(JSON.stringify(r.effect))}</code>
                </div>
              `).join("") || `<div class="dim">No rules yet.</div>`}
            </div>
            <div class="card">
              <div class="card-header"><h3 class="card-title">Knowledge Base / SOP (${selected.kb_articles.length})</h3><button class="btn btn-sm" id="btn-add-kb">+ Add KB Article</button></div>
              ${selected.kb_articles.map((k) => `
                <div style="border:1px solid var(--border);border-radius:8px;padding:10px;margin-bottom:8px;">
                  <div class="flex-gap" style="justify-content:space-between;">
                    <strong>${esc(k.title)}</strong>
                    <button class="btn btn-danger btn-sm" data-del-kb="${esc(k.id)}">Remove</button>
                  </div>
                  <div class="dim mt-1">${esc(k.content)}</div>
                </div>
              `).join("") || `<div class="dim">No KB articles yet.</div>`}
            </div>
          </div>
        </div>
      ` : ""}
    `;

    document.querySelectorAll("[data-sel-dom]").forEach((b) => {
      b.addEventListener("click", () => { state.selectedDomainId = b.dataset.selDom; renderDomains(); });
    });
    document.getElementById("btn-save-dom")?.addEventListener("click", async () => {
      try {
        const policy = {
          ...selected.policy,
          auto_approve_enabled: document.getElementById("dom-auto").value === "true",
          min_auto_confidence: Number(document.getElementById("dom-conf").value),
          max_auto_risk_score: Number(document.getElementById("dom-risk").value),
          max_auto_refund_minor: Number(document.getElementById("dom-reflim").value),
        };
        await api(`/api/domains/${selected.id}`, {
          method: "PUT",
          body: {
            categories: document.getElementById("dom-cats").value.split(",").map((x) => x.trim()).filter(Boolean),
            allowed_actions: document.getElementById("dom-acts").value.split(",").map((x) => x.trim()).filter(Boolean),
            system_instructions: document.getElementById("dom-inst").value,
            policy,
          },
        });
        toast("Domain configuration saved!");
        renderDomains();
      } catch (err) { toast(err.message, "err"); }
    });
    document.getElementById("btn-del-dom")?.addEventListener("click", async () => {
      if (!confirm(`Delete domain '${selected.id}' and its rules/KB?`)) return;
      try {
        await api(`/api/domains/${selected.id}`, { method: "DELETE" });
        state.selectedDomainId = null;
        toast("Domain deleted.");
        renderDomains();
      } catch (err) { toast(err.message, "err"); }
    });
    document.querySelectorAll("[data-del-rule]").forEach((b) => {
      b.addEventListener("click", async () => {
        await api(`/api/domains/${selected.id}/rules/${b.dataset.delRule}`, { method: "DELETE" });
        toast("Rule removed.");
        renderDomains();
      });
    });
    document.querySelectorAll("[data-del-kb]").forEach((b) => {
      b.addEventListener("click", async () => {
        await api(`/api/domains/${selected.id}/kb/${b.dataset.delKb}`, { method: "DELETE" });
        toast("KB article removed.");
        renderDomains();
      });
    });
    document.getElementById("btn-new-domain").addEventListener("click", openNewDomainModal);
    document.getElementById("btn-add-rule")?.addEventListener("click", () => openAddRuleModal(selected.id));
    document.getElementById("btn-add-kb")?.addEventListener("click", () => openAddKbModal(selected.id));
  }

  function openModal(html) {
    const root = document.getElementById("modal-root");
    root.innerHTML = `<div class="modal-backdrop" id="modal-bg"><div class="modal">${html}</div></div>`;
    document.getElementById("modal-bg").addEventListener("click", (e) => { if (e.target.id === "modal-bg") root.innerHTML = ""; });
    root.querySelectorAll("[data-close-modal]").forEach((b) => b.addEventListener("click", () => { root.innerHTML = ""; }));
  }

  function openNewDomainModal() {
    openModal(`
      <h3 class="card-title">Create Custom Triage Domain</h3>
      <form id="new-dom-form" class="mt-2">
        <div class="grid-2">
          <div class="form-row"><label>Slug ID (lowercase)</label><input id="nd-id" placeholder="logistics" required /></div>
          <div class="form-row"><label>Display Name</label><input id="nd-name" placeholder="Logistics & Shipping" required /></div>
        </div>
        <div class="form-row"><label>Description</label><input id="nd-desc" placeholder="Handles delayed parcels, damaged goods, and carrier claims." /></div>
        <div class="form-row"><label>Categories (comma-separated)</label><input id="nd-cats" value="delayed_shipment,damaged_item,lost_package,general" required /></div>
        <div class="form-row"><label>Allowed Actions</label><input id="nd-acts" value="draft_reply,request_info,assign_queue,escalate,refund_payment,create_payment_link,send_webhook,close_resolved" required /></div>
        <div class="form-row"><label>AI System Instructions</label><textarea id="nd-inst" placeholder="Explain domain triage criteria..."></textarea></div>
        <div class="flex-gap"><button type="submit" class="btn btn-primary btn-sm">Create Domain</button><button type="button" class="btn btn-sm" data-close-modal>Cancel</button></div>
      </form>
    `);
    document.getElementById("new-dom-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const { data } = await api("/api/domains", {
          method: "POST",
          body: {
            id: document.getElementById("nd-id").value.trim().toLowerCase(),
            name: document.getElementById("nd-name").value.trim(),
            description: document.getElementById("nd-desc").value.trim(),
            categories: document.getElementById("nd-cats").value.split(",").map((x) => x.trim()).filter(Boolean),
            allowed_actions: document.getElementById("nd-acts").value.split(",").map((x) => x.trim()).filter(Boolean),
            system_instructions: document.getElementById("nd-inst").value,
          },
        });
        document.getElementById("modal-root").innerHTML = "";
        state.selectedDomainId = data.id;
        toast(`Created domain '${data.name}'!`);
        renderDomains();
      } catch (err) { toast(err.message, "err"); }
    });
  }

  function openAddRuleModal(domainId) {
    openModal(`
      <h3 class="card-title">Add Guardrail Rule (${esc(domainId)})</h3>
      <form id="new-rule-form" class="mt-2">
        <div class="form-row"><label>Rule Name</label><input id="nr-name" required placeholder="e.g. Escalate VIP Refunds" /></div>
        <div class="form-row"><label>Description</label><input id="nr-desc" placeholder="Require manual sign-off when triggered." /></div>
        <div class="form-row"><label>Conditions JSON</label><textarea id="nr-cond" class="code-box">{"keyword_any": ["vip", "enterprise"], "amount_minor_gt": 5000}</textarea></div>
        <div class="form-row"><label>Effect JSON</label><textarea id="nr-eff" class="code-box">{"require_human_approval": true, "min_priority": "P2", "reason": "VIP high-value rule triggered"}</textarea></div>
        <div class="flex-gap"><button type="submit" class="btn btn-primary btn-sm">Save Rule</button><button type="button" class="btn btn-sm" data-close-modal>Cancel</button></div>
      </form>
    `);
    document.getElementById("new-rule-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api(`/api/domains/${domainId}/rules`, {
          method: "POST",
          body: {
            name: document.getElementById("nr-name").value.trim(),
            description: document.getElementById("nr-desc").value.trim(),
            conditions: JSON.parse(document.getElementById("nr-cond").value),
            effect: JSON.parse(document.getElementById("nr-eff").value),
          },
        });
        document.getElementById("modal-root").innerHTML = "";
        toast("Guardrail rule added!");
        renderDomains();
      } catch (err) { toast(err.message, "err"); }
    });
  }

  function openAddKbModal(domainId) {
    openModal(`
      <h3 class="card-title">Add KB / SOP Article (${esc(domainId)})</h3>
      <form id="new-kb-form" class="mt-2">
        <div class="form-row"><label>Title</label><input id="nk-title" required /></div>
        <div class="form-row"><label>Tags (comma-separated)</label><input id="nk-tags" placeholder="refund, policy, sla" /></div>
        <div class="form-row"><label>Content</label><textarea id="nk-content" required></textarea></div>
        <div class="flex-gap"><button type="submit" class="btn btn-primary btn-sm">Add Article</button><button type="button" class="btn btn-sm" data-close-modal>Cancel</button></div>
      </form>
    `);
    document.getElementById("new-kb-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api(`/api/domains/${domainId}/kb`, {
          method: "POST",
          body: {
            title: document.getElementById("nk-title").value.trim(),
            tags: document.getElementById("nk-tags").value.split(",").map((x) => x.trim()).filter(Boolean),
            content: document.getElementById("nk-content").value.trim(),
          },
        });
        document.getElementById("modal-root").innerHTML = "";
        toast("KB article added!");
        renderDomains();
      } catch (err) { toast(err.message, "err"); }
    });
  }

  // ---------- 5. PAYMENT GATEWAY ----------
  async function renderGateway() {
    const [{ data: ov }, { data: pis }] = await Promise.all([
      api("/api/gateway/overview"),
      api("/api/gateway/payment-intents"),
    ]);

    mainEl().innerHTML = `
      <div class="page-header">
        <div>
          <h1>Sandbox Payment Gateway</h1>
          <p>Hosted checkout sessions, cards/UPI/NetBanking/Wallet, two-step auth/capture, refunds, idempotency keys &amp; HMAC webhooks.</p>
        </div>
        <button class="btn btn-primary btn-sm" id="btn-create-pi">+ Create Payment Intent</button>
      </div>

      <div class="kpi-grid">
        ${ov.volumes.map((v) => `
          <div class="kpi-card">
            <div class="kpi-label">${esc(v.currency)} Captured</div>
            <div class="kpi-val">${esc(v.captured_display)}</div>
            <div class="kpi-sub">Refunded ${esc(v.refunded_display)} · Fees ${esc(v.fees_display)}</div>
          </div>
        `).join("")}
        <div class="kpi-card"><div class="kpi-label">Customers</div><div class="kpi-val">${ov.customer_count}</div><div class="kpi-sub">Linked to triage context</div></div>
        <div class="kpi-card"><div class="kpi-label">Webhook Delivery</div><div class="kpi-val">${ov.webhooks_succeeded}/${ov.webhooks_total}</div><div class="kpi-sub">HMAC-SHA256 signed</div></div>
      </div>

      <div class="card">
        <div class="card-header"><h3 class="card-title">Payment Intents (${pis.length})</h3><span class="dim">Click "Send to Triage" on any payment to route it through the 8-stage agent</span></div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>Payment Intent</th><th>Customer</th><th>Amount</th><th>Status</th><th>Method / Risk</th><th>Actions</th></tr>
            </thead>
            <tbody>
              ${pis.map((p) => `
                <tr>
                  <td><code class="mono">${esc(p.id)}</code><div class="dim">${esc(p.description)}</div></td>
                  <td>${esc(p.customer_email || "guest")}<div class="dim mono">${esc(p.customer_id || "")}</div></td>
                  <td><strong>${esc(p.amount_display)}</strong><div class="dim">${esc(p.capture_method)}${p.amount_refunded_minor ? ` · ref ${p.amount_refunded_minor / 100}` : ""}</div></td>
                  <td>${statusBadge(p.status)}${p.failure_code ? `<div class="dim">${esc(p.failure_code)}</div>` : ""}</td>
                  <td>${esc(p.payment_method_summary || "—")}<div class="dim">risk ${esc(p.risk_score)}/100</div></td>
                  <td>
                    <div class="flex-gap">
                      ${["requires_payment_method", "requires_action", "failed"].includes(p.status) ? `<a class="btn btn-cyan btn-sm" href="${esc(p.checkout_url)}" target="_blank">Checkout ↗</a>` : ""}
                      ${p.status === "requires_capture" ? `<button class="btn btn-success btn-sm" data-pi-cap="${esc(p.id)}">Capture</button><button class="btn btn-danger btn-sm" data-pi-void="${esc(p.id)}">Void</button>` : ""}
                      ${["succeeded", "partially_refunded"].includes(p.status) ? `<button class="btn btn-sm" data-pi-ref="${esc(p.id)}" data-pi-max="${p.amount_refundable_minor}" data-pi-cur="${esc(p.currency)}">Refund</button>` : ""}
                      <button class="btn btn-sm" data-pi-triage="${esc(p.id)}">Triage</button>
                    </div>
                  </td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      </div>
    `;

    document.getElementById("btn-create-pi").addEventListener("click", openCreatePiModal);
    document.querySelectorAll("[data-pi-cap]").forEach((b) => {
      b.addEventListener("click", async () => {
        try {
          await api(`/api/gateway/payment-intents/${b.dataset.piCap}/capture`, { method: "POST", body: {} });
          toast("Captured authorized payment!");
          renderGateway();
        } catch (err) { toast(err.message, "err"); }
      });
    });
    document.querySelectorAll("[data-pi-void]").forEach((b) => {
      b.addEventListener("click", async () => {
        try {
          await api(`/api/gateway/payment-intents/${b.dataset.piVoid}/void`, { method: "POST" });
          toast("Authorization voided & hold released.");
          renderGateway();
        } catch (err) { toast(err.message, "err"); }
      });
    });
    document.querySelectorAll("[data-pi-ref]").forEach((b) => {
      b.addEventListener("click", async () => {
        const max = Number(b.dataset.piMax);
        const input = prompt(`Refund amount in minor units (max ${max}, ${b.dataset.piCur}):`, String(max));
        if (!input) return;
        const reason = prompt("Refund reason:", "requested_by_customer") || "requested_by_customer";
        try {
          const { data: rf } = await api(`/api/gateway/payment-intents/${b.dataset.piRef}/refund`, {
            method: "POST",
            body: { amount_minor: Number(input), reason, initiated_by: "dashboard" },
          });
          toast(`Refunded ${rf.amount_display} (${rf.id})!`);
          renderGateway();
        } catch (err) { toast(err.message, "err"); }
      });
    });
    document.querySelectorAll("[data-pi-triage]").forEach((b) => {
      b.addEventListener("click", async () => {
        try {
          const { data: item } = await api(`/api/gateway/payment-intents/${b.dataset.piTriage}/send-to-triage`, { method: "POST" });
          toast(`Sent to triage pipeline (${item.id})`);
          await refreshChrome();
          openItemDrawer(item.id);
        } catch (err) { toast(err.message, "err"); }
      });
    });
  }

  function openCreatePiModal() {
    const idemp = `idem_${Math.random().toString(36).slice(2, 10)}`;
    openModal(`
      <h3 class="card-title">Create Payment Intent &amp; Checkout Link</h3>
      <form id="pi-form" class="mt-2">
        <div class="grid-2">
          <div class="form-row"><label>Amount (major, e.g. 49.99)</label><input id="pi-amt" type="number" step="0.01" min="0.50" value="49.99" required /></div>
          <div class="form-row"><label>Currency</label><select id="pi-cur"><option>USD</option><option>INR</option><option>EUR</option><option>GBP</option></select></div>
        </div>
        <div class="grid-2">
          <div class="form-row"><label>Customer Email</label><input id="pi-email" value="buyer@example.com" /></div>
          <div class="form-row"><label>Capture Method</label><select id="pi-cap"><option value="automatic">automatic</option><option value="manual">manual (auth hold)</option></select></div>
        </div>
        <div class="form-row"><label>Description</label><input id="pi-desc" value="Pro Plan Sandbox Subscription" /></div>
        <div class="form-row"><label>Idempotency-Key Header (prevents duplicate charges)</label><input id="pi-idemp" value="${esc(idemp)}" /></div>
        <div class="flex-gap">
          <button type="submit" class="btn btn-primary btn-sm">Create Checkout Link</button>
          <button type="button" class="btn btn-sm" data-close-modal>Cancel</button>
        </div>
      </form>
    `);
    document.getElementById("pi-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const amountMinor = Math.round(Number(document.getElementById("pi-amt").value) * 100);
        const { data: pi, headers } = await api("/api/gateway/payment-intents", {
          method: "POST",
          headers: { "Idempotency-Key": document.getElementById("pi-idemp").value.trim() },
          body: {
            amount_minor: amountMinor,
            currency: document.getElementById("pi-cur").value,
            customer_email: document.getElementById("pi-email").value.trim(),
            capture_method: document.getElementById("pi-cap").value,
            description: document.getElementById("pi-desc").value.trim(),
          },
        });
        document.getElementById("modal-root").innerHTML = "";
        const replayed = headers.get("X-Idempotency-Replayed") === "true";
        toast(replayed ? `Idempotent replay returned ${pi.id}` : `Created ${pi.id}!`);
        renderGateway();
      } catch (err) { toast(err.message, "err"); }
    });
  }

  // ---------- 6. LEDGER ----------
  async function renderLedger() {
    const { data: led } = await api("/api/gateway/ledger");
    mainEl().innerHTML = `
      <div class="page-header">
        <div>
          <h1>Double-Entry Ledger</h1>
          <p>Every capture, authorization hold, void, fee split, and refund posts balanced debits and credits in integer minor units.</p>
        </div>
      </div>
      <div class="banner ${led.balanced ? "ok" : "err"}">
        <div><strong>Ledger Invariant:</strong> ${led.balanced ? "BALANCED ✓ — SUM(debits) equals SUM(credits) across every currency." : "UNBALANCED — mismatch detected!"}</div>
        <span class="mono">${esc(JSON.stringify(led.totals_by_currency))}</span>
      </div>
      <div class="card">
        <h3 class="card-title">Account Trial Balances</h3>
        <div class="table-wrap mt-2">
          <table>
            <thead><tr><th>Currency</th><th>Account</th><th>Debits (minor)</th><th>Credits (minor)</th><th>Net Balance</th></tr></thead>
            <tbody>
              ${led.accounts.map((a) => `
                <tr>
                  <td><span class="badge muted">${esc(a.currency)}</span></td>
                  <td class="mono">${esc(a.account)}</td>
                  <td class="mono">${esc(a.debits_minor)}</td>
                  <td class="mono">${esc(a.credits_minor)}</td>
                  <td><strong>${esc(a.balance_display)}</strong></td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <h3 class="card-title">Recent Journal Entries (${led.recent_entries.length})</h3>
        <div class="table-wrap mt-2">
          <table>
            <thead><tr><th>Journal</th><th>Account</th><th>Dir</th><th>Amount</th><th>Ref</th><th>Description</th></tr></thead>
            <tbody>
              ${led.recent_entries.map((e) => `
                <tr>
                  <td class="mono dim">${esc(e.journal_id)}</td>
                  <td class="mono">${esc(e.account)}</td>
                  <td><span class="badge ${e.direction === 'debit' ? 'info' : 'ok'}">${esc(e.direction)}</span></td>
                  <td class="mono">${esc(e.amount_display)}</td>
                  <td class="dim">${esc(e.ref_type)} · <code class="mono">${esc(e.ref_id)}</code></td>
                  <td class="dim">${esc(e.description)}</td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      </div>
    `;
  }

  // ---------- 7. WEBHOOKS & HMAC ----------
  async function renderWebhooks() {
    const { data: wh } = await api("/api/gateway/webhooks");
    const localEp = wh.endpoints.find((e) => e.id === "we_local_inbox");
    mainEl().innerHTML = `
      <div class="page-header">
        <div>
          <h1>Signed Webhooks &amp; HMAC Verifier</h1>
          <p>Header format: <code>X-PayHub-Signature: t={unix_ts},v1={hmac_sha256(secret, ts + "." + raw_body)}</code></p>
        </div>
        <div class="flex-gap">
          <button class="btn btn-cyan btn-sm" id="btn-wh-fire">Test-Fire Signed Webhook</button>
          <button class="btn btn-primary btn-sm" id="btn-wh-add">+ Add Endpoint</button>
        </div>
      </div>

      <div class="card">
        <h3 class="card-title">Registered Endpoints (${wh.endpoints.length})</h3>
        <div class="table-wrap mt-2">
          <table>
            <thead><tr><th>URL / Description</th><th>Events</th><th>Signing Secret</th><th>Actions</th></tr></thead>
            <tbody>
              ${wh.endpoints.map((ep) => `
                <tr>
                  <td><code class="mono">${esc(ep.url)}</code><div class="dim">${esc(ep.description)}</div></td>
                  <td>${ep.events.map((ev) => `<span class="badge muted">${esc(ev)}</span>`).join(" ")}</td>
                  <td class="mono dim">${esc(ep.secret)}</td>
                  <td><button class="btn btn-danger btn-sm" data-del-ep="${esc(ep.id)}">Delete</button></td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      </div>

      <div class="grid-2">
        <div class="card">
          <h3 class="card-title">Built-in Local Receiver Inbox (${wh.local_inbox.length})</h3>
          <div style="max-height:360px;overflow-y:auto;" class="mt-2">
            ${wh.local_inbox.map((m) => `
              <div style="border:1px solid var(--border);border-radius:8px;padding:10px;margin-bottom:8px;">
                <div class="flex-gap" style="justify-content:space-between;">
                  <strong>${esc(m.event_type)}</strong>
                  <span class="badge ${m.verified ? 'ok' : 'err'}">${m.verified ? 'HMAC Valid ✓' : 'Invalid'}</span>
                </div>
                <div class="dim mono mt-1" style="word-break:break-all;">${esc(m.signature_header)}</div>
                <pre class="json-view mt-1" style="max-height:110px;">${esc(m.raw_body)}</pre>
              </div>
            `).join("") || `<div class="dim">No webhook events received yet. Click "Test-Fire Signed Webhook"!</div>`}
          </div>
        </div>

        <div class="card">
          <h3 class="card-title">HMAC Signature Verifier Tool</h3>
          <div class="form-row mt-2"><label>Endpoint Secret</label><input id="ver-secret" value="${esc(localEp?.secret || "")}" /></div>
          <div class="form-row"><label>X-PayHub-Signature Header</label><input id="ver-sig" value="${esc(wh.local_inbox[0]?.signature_header || "")}" placeholder="t=...,v1=..." /></div>
          <div class="form-row"><label>Exact Raw Body</label><textarea id="ver-body" class="code-box">${esc(wh.local_inbox[0]?.raw_body || "")}</textarea></div>
          <div class="flex-gap">
            <button class="btn btn-primary btn-sm" id="btn-verify-sig">Verify Signature</button>
            <span id="ver-result"></span>
          </div>
        </div>
      </div>

      <div class="card">
        <h3 class="card-title">Recent Delivery Attempts (${wh.deliveries.length})</h3>
        <div class="table-wrap mt-2">
          <table>
            <thead><tr><th>Event</th><th>Status</th><th>HTTP</th><th>Attempts</th><th>Latency</th><th>Actions</th></tr></thead>
            <tbody>
              ${wh.deliveries.map((d) => `
                <tr>
                  <td><strong>${esc(d.event_type)}</strong><div class="dim mono">${esc(d.id)}</div></td>
                  <td>${statusBadge(d.status)}</td>
                  <td class="mono">${esc(d.status_code ?? "—")}</td>
                  <td class="mono">${esc(d.attempts)}</td>
                  <td class="mono dim">${esc(d.latency_ms)}ms</td>
                  <td><button class="btn btn-sm" data-retry-wh="${esc(d.id)}">Retry</button></td>
                </tr>
              `).join("") || `<tr><td colspan="6" class="dim">No deliveries yet.</td></tr>`}
            </tbody>
          </table>
        </div>
      </div>
    `;

    document.getElementById("btn-wh-fire").addEventListener("click", async () => {
      try {
        const { data } = await api("/api/gateway/webhooks/test-fire", { method: "POST" });
        toast(`Fired ${data.fired} signed webhook(s)!`);
        renderWebhooks();
      } catch (err) { toast(err.message, "err"); }
    });
    document.getElementById("btn-wh-add").addEventListener("click", () => {
      openModal(`
        <h3 class="card-title">Add Webhook Endpoint</h3>
        <form id="add-ep-form" class="mt-2">
          <div class="form-row"><label>Destination URL</label><input id="ep-url" placeholder="https://example.com/webhooks" required /></div>
          <div class="form-row"><label>Description</label><input id="ep-desc" /></div>
          <div class="form-row"><label>Events (comma-separated or *)</label><input id="ep-evs" value="*" /></div>
          <div class="flex-gap"><button type="submit" class="btn btn-primary btn-sm">Register</button><button type="button" class="btn btn-sm" data-close-modal>Cancel</button></div>
        </form>
      `);
      document.getElementById("add-ep-form").addEventListener("submit", async (e) => {
        e.preventDefault();
        try {
          await api("/api/gateway/webhooks/endpoints", {
            method: "POST",
            body: {
              url: document.getElementById("ep-url").value.trim(),
              description: document.getElementById("ep-desc").value.trim(),
              events: document.getElementById("ep-evs").value.split(",").map((x) => x.trim()).filter(Boolean),
            },
          });
          document.getElementById("modal-root").innerHTML = "";
          toast("Webhook endpoint registered!");
          renderWebhooks();
        } catch (err) { toast(err.message, "err"); }
      });
    });
    document.querySelectorAll("[data-del-ep]").forEach((b) => {
      b.addEventListener("click", async () => {
        await api(`/api/gateway/webhooks/endpoints/${b.dataset.delEp}`, { method: "DELETE" });
        toast("Endpoint deleted.");
        renderWebhooks();
      });
    });
    document.querySelectorAll("[data-retry-wh]").forEach((b) => {
      b.addEventListener("click", async () => {
        await api(`/api/gateway/webhooks/deliveries/${b.dataset.retryWh}/retry`, { method: "POST" });
        toast("Webhook retried.");
        renderWebhooks();
      });
    });
    document.getElementById("btn-verify-sig").addEventListener("click", async () => {
      try {
        const { data } = await api("/api/gateway/webhooks/verify", {
          method: "POST",
          body: {
            secret: document.getElementById("ver-secret").value,
            raw_body: document.getElementById("ver-body").value,
            signature_header: document.getElementById("ver-sig").value,
            tolerance_seconds: 86400,
          },
        });
        document.getElementById("ver-result").innerHTML = `<span class="badge ${data.valid ? 'ok' : 'err'}">${esc(data.reason)}</span>`;
      } catch (err) { toast(err.message, "err"); }
    });
  }

  // ---------- 8. AUDIT LOG ----------
  async function renderAudit(stageFilter = "") {
    const qs = stageFilter ? `?stage=${encodeURIComponent(stageFilter)}` : "";
    const { data: logs } = await api(`/api/audit/logs${qs}`);
    mainEl().innerHTML = `
      <div class="page-header">
        <div>
          <h1>Immutable Hash-Chained Audit Log</h1>
          <p>Every stage transition, LLM call, approval override, refund, and config edit is SHA-256 chained from genesis.</p>
        </div>
        <div class="flex-gap">
          <button class="btn btn-success btn-sm" id="btn-verify-chain">Verify Chain Integrity</button>
          <a class="btn btn-sm" href="/api/audit/export.csv">Export CSV</a>
        </div>
      </div>
      ${state.lastVerify ? `<div class="banner ${state.lastVerify.valid ? 'ok' : 'err'}"><div><strong>Integrity Check:</strong> ${state.lastVerify.valid ? `VERIFIED ✓ — ${state.lastVerify.checked_count} entries intact (tip ${String(state.lastVerify.tip_hash).slice(0, 16)}…)` : `TAMPER DETECTED: ${esc(state.lastVerify.reason)}`}</div></div>` : ""}
      <div class="card">
        <div class="flex-gap" style="margin-bottom:12px;">
          <select id="aud-stage" style="max-width:190px;">
            <option value="">All stages</option>
            ${["system", "config", "gateway", "input", "clean", "plan", "context", "decide", "approval", "act", "log"].map((st) => `<option value="${st}" ${st === stageFilter ? "selected" : ""}>${st}</option>`).join("")}
          </select>
          <button class="btn btn-sm" id="aud-apply">Filter</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Seq</th><th>Time</th><th>Stage</th><th>Event</th><th>Item</th><th>Actor</th><th>Entry Hash</th></tr></thead>
            <tbody>
              ${logs.map((l) => `
                <tr>
                  <td class="mono">${esc(l.seq)}</td>
                  <td class="dim">${esc(formatTs(l.created_at))}</td>
                  <td><span class="badge muted">${esc(l.stage)}</span></td>
                  <td>${esc(l.event_type)}</td>
                  <td class="mono dim">${esc(l.item_id || "—")}</td>
                  <td class="dim">${esc(l.actor)}</td>
                  <td class="mono dim">${esc(String(l.entry_hash).slice(0, 14))}…</td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      </div>
    `;
    document.getElementById("aud-apply").addEventListener("click", () => renderAudit(document.getElementById("aud-stage").value));
    document.getElementById("btn-verify-chain").addEventListener("click", async () => {
      const { data } = await api("/api/audit/verify");
      state.lastVerify = data;
      toast(data.valid ? `Audit chain valid (${data.checked_count} entries)!` : "Integrity failure detected!", data.valid ? "ok" : "err");
      renderAudit(stageFilter);
    });
  }

  // ---------- 9. SETTINGS ----------
  async function renderSettings() {
    const { data: cfg } = await api("/api/settings");
    mainEl().innerHTML = `
      <div class="page-header">
        <div>
          <h1>AI &amp; Payment Gateway Settings</h1>
          <p>API keys are stored locally in SQLite (or read from <code>.env</code>) and always masked when returned to the browser.</p>
        </div>
      </div>
      <div class="grid-2">
        <div class="card">
          <h3 class="card-title">AI-First LLM Provider</h3>
          <form id="settings-form" class="mt-2">
            <div class="form-row">
              <label>Provider</label>
              <select id="set-provider">
                <option value="gemini" ${cfg.llm_provider === "gemini" ? "selected" : ""}>Google Gemini</option>
                <option value="openai" ${cfg.llm_provider === "openai" ? "selected" : ""}>OpenAI</option>
                <option value="anthropic" ${cfg.llm_provider === "anthropic" ? "selected" : ""}>Anthropic Claude</option>
                <option value="openai_compatible" ${cfg.llm_provider === "openai_compatible" ? "selected" : ""}>OpenAI-Compatible (Groq / Ollama / vLLM)</option>
              </select>
            </div>
            <div class="form-row">
              <label>Model Name</label>
              <div class="flex-gap">
                <input id="set-model" value="${esc(cfg.llm_model)}" list="available-models-list" style="flex:1;" />
                <button type="button" class="btn btn-sm" id="btn-fetch-models">Fetch Models</button>
              </div>
              <datalist id="available-models-list"></datalist>
            </div>
            <div class="form-row">
              <label>API Key ${cfg.has_api_key ? `<span class="badge ok">Configured: ${esc(cfg.api_key_masked)}</span>` : `<span class="badge warn">Not Set</span>`}</label>
              <input id="set-key" type="password" placeholder="${cfg.has_api_key ? "Leave blank to keep current key" : "Paste your LLM API key"}" />
            </div>
            <div class="form-row"><label>Custom Base URL (optional, required for openai_compatible)</label><input id="set-url" value="${esc(cfg.llm_base_url)}" placeholder="https://api.groq.com/openai/v1" /></div>
            <div class="grid-2">
              <div class="form-row"><label>Temperature</label><input id="set-temp" type="number" step="0.05" min="0" max="2" value="${esc(cfg.llm_temperature)}" /></div>
              <div class="form-row"><label>Timeout (seconds)</label><input id="set-timeout" type="number" min="5" max="180" value="${esc(cfg.llm_timeout_seconds)}" /></div>
            </div>
            <div class="flex-gap mt-2">
              <button type="submit" class="btn btn-primary btn-sm">Save Settings</button>
              <button type="button" class="btn btn-cyan btn-sm" id="btn-test-llm">Test LLM Connection</button>
            </div>
            <div id="test-llm-out" class="mt-2"></div>
          </form>
        </div>

        <div class="card">
          <h3 class="card-title">Sandbox Payment Gateway Config</h3>
          <form id="gw-settings-form" class="mt-2">
            <div class="form-row"><label>Platform Fee (basis points, 250 = 2.50%)</label><input id="gs-bps" type="number" value="${esc(cfg.gateway_platform_fee_bps)}" /></div>
            <div class="form-row"><label>Fixed Fee (minor units, 30 = $0.30)</label><input id="gs-fix" type="number" value="${esc(cfg.gateway_fixed_fee_minor)}" /></div>
            <div class="form-row"><label>Public Base URL (for checkout links)</label><input id="gs-base" value="${esc(cfg.gateway_public_base_url)}" /></div>
            <div class="form-row">
              <label>Auto-Triage Failed Checkout Payments</label>
              <select id="gs-auto">
                <option value="false" ${!cfg.auto_triage_failed_payments ? "selected" : ""}>Disabled (manual "Send to Triage" button)</option>
                <option value="true" ${cfg.auto_triage_failed_payments ? "selected" : ""}>Enabled (auto-create Billing triage run on failure)</option>
              </select>
            </div>
            <button type="submit" class="btn btn-primary btn-sm">Save Gateway Config</button>
          </form>
        </div>
      </div>
    `;

    document.getElementById("set-provider").addEventListener("change", (e) => {
      const defaults = cfg.provider_default_models || {};
      if (defaults[e.target.value]) document.getElementById("set-model").value = defaults[e.target.value];
    });
    document.getElementById("settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/settings", {
          method: "PUT",
          body: {
            llm_provider: document.getElementById("set-provider").value,
            llm_model: document.getElementById("set-model").value.trim(),
            llm_api_key: document.getElementById("set-key").value.trim() || undefined,
            llm_base_url: document.getElementById("set-url").value.trim(),
            llm_temperature: Number(document.getElementById("set-temp").value),
            llm_timeout_seconds: Number(document.getElementById("set-timeout").value),
          },
        });
        toast("LLM settings saved!");
        renderSettings();
      } catch (err) { toast(err.message, "err"); }
    });
    document.getElementById("gw-settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/settings", {
          method: "PUT",
          body: {
            gateway_platform_fee_bps: Number(document.getElementById("gs-bps").value),
            gateway_fixed_fee_minor: Number(document.getElementById("gs-fix").value),
            gateway_public_base_url: document.getElementById("gs-base").value.trim(),
            auto_triage_failed_payments: document.getElementById("gs-auto").value === "true",
          },
        });
        toast("Gateway config saved!");
        renderSettings();
      } catch (err) { toast(err.message, "err"); }
    });
    document.getElementById("btn-fetch-models").addEventListener("click", async () => {
      const out = document.getElementById("test-llm-out");
      out.innerHTML = `<span class="dim">Fetching available models for your saved key...</span>`;
      try {
        const { data } = await api("/api/settings/models");
        if (!data.ok) {
          out.innerHTML = `<div class="banner err" style="display:block;">${esc(data.error)}</div>`;
          return;
        }
        const dl = document.getElementById("available-models-list");
        dl.innerHTML = (data.models || []).map((m) => `<option value="${esc(m)}"></option>`).join("");
        out.innerHTML = `<div class="banner ok" style="display:block;">Found ${data.models.length} active model(s). Click the Model Name input to pick one, e.g. <code>${esc((data.models.find((m) => m.includes("flash")) || data.models[0] || ""))}</code></div>`;
      } catch (err) {
        out.innerHTML = `<div class="banner err" style="display:block;">${esc(err.message)}</div>`;
      }
    });
    document.getElementById("btn-test-llm").addEventListener("click", async () => {
      const out = document.getElementById("test-llm-out");
      out.innerHTML = `<span class="dim">Testing connection...</span>`;
      try {
        const { data } = await api("/api/settings/test-llm", { method: "POST" });
        if (data.ok) {
          out.innerHTML = `<div class="banner ok">Connected to ${esc(data.provider)}/${esc(data.model)} in ${esc(data.latency_ms)}ms (${esc(data.tokens)} tokens)</div>`;
        } else {
          out.innerHTML = `<div class="banner err" style="display:block;">Failed: ${esc(data.error)}</div>`;
        }
      } catch (err) {
        out.innerHTML = `<div class="banner err" style="display:block;">${esc(err.message)}</div>`;
      }
    });
  }

  // Bootstrap nav bindings
  document.querySelectorAll(".nav-btn").forEach((b) => {
    b.addEventListener("click", () => switchView(b.dataset.view));
  });
  renderView();
})();
