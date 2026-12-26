(() => {
  const STAGES = [
    {
      num: "01", label: "Input", tag: "ingest",
      title: "01 · Input — Immutable Event Capture",
      desc: "Validates tickets, emails, support portal messages, or payment webhooks across any configured domain and stores the raw payload with its SHA-256 digest.",
      sample: `{
  "domain_id": "billing",
  "source": "website_portal",
  "subject": "Charged twice ($149.00)",
  "transaction_id": "pi_dup1001b"
}`,
    },
    {
      num: "02", label: "Clean", tag: "redact",
      title: "02 · Clean — Deterministic Sanitization & PII Scrubbing",
      desc: "Strips HTML/scripts, redacts Luhn-valid card PANs, CVVs, SSNs, passwords, and API keys before any LLM call. Extracts emails, amounts, payment IDs, and duplicate fingerprints.",
      sample: `Before: "Card 4532 0151 1283 0366 CVV: 842 key sk-proj-..."
After : "Card [REDACTED_CARD:****0366] CVV: [REDACTED_CVV] key [REDACTED_SECRET]"`,
    },
    {
      num: "03", label: "Plan", tag: "AI-first",
      title: "03 · Plan — AI-First Investigation Blueprint",
      desc: "Calls your configured LLM (Gemini, OpenAI, Anthropic, or OpenAI-compatible) to produce a structured investigation plan and choose typed read-only context lookups.",
      sample: `{
  "suspected_category": "duplicate_charge",
  "context_lookups": [
    {"tool": "customer_payments", "target": "cus_aria"},
    {"tool": "domain_kb", "target": "duplicate refund"}
  ]
}`,
    },
    {
      num: "04", label: "Context", tag: "verify",
      title: "04 · Check Context — Grounding in Real Gateway & KB Data",
      desc: "Executes read-only queries against payment intents, refundable balances, prior customer refund counts, duplicate tickets, ledger totals, webhook logs, and domain KB articles.",
      sample: `{
  "transactions_found": 2,
  "primary_transaction_status": "succeeded",
  "primary_refundable_minor": 14900,
  "customer_refund_count": 0
}`,
    },
    {
      num: "05", label: "Decide", tag: "AI + rules",
      title: "05 · Decide — AI Recommendation + Hard Guardrails",
      desc: "LLM proposes category, priority, risk score, confidence, action, and customer reply. Deterministic policy rules then enforce mandatory human approval and escalate priority when thresholds trigger.",
      sample: `{
  "priority": "P1 (escalated by Chargeback Rule)",
  "recommended_action": {"type": "refund_payment", "amount_minor": 14900},
  "approval_required": true
}`,
    },
    {
      num: "06", label: "Approve", tag: "human",
      title: "06 · Human Approval — Safe Execution Gate",
      desc: "Pauses risky or policy-flagged items in the Approval Queue. Operators can Approve as-is, Modify & Approve (e.g., partial refund), Reject with reason, or Re-run with guidance.",
      sample: `{
  "status": "modified_and_approved",
  "reviewer": "billing_lead",
  "note": "Approved partial $50 courtesy credit"
}`,
    },
    {
      num: "07", label: "Act", tag: "execute",
      title: "07 · Act — Idempotent Gateway & Workflow Execution",
      desc: "Executes refunds, voids, captures, payment links, signed webhooks, queue assignments, or reply drafts directly against the built-in sandbox payment gateway.",
      sample: `{
  "action_type": "refund_payment",
  "status": "succeeded",
  "summary": "Refunded $149.00 on pi_dup1001b"
}`,
    },
    {
      num: "08", label: "Log", tag: "audit",
      title: "08 · Log — Tamper-Evident SHA-256 Hash Chain",
      desc: "Every stage transition, token count, approval diff, and ledger movement is linked via SHA-256(prev_hash + payload). One click verifies the full chain from genesis.",
      sample: `{
  "prev_hash": "9a3f8c...",
  "entry_hash": "4d20e1...",
  "integrity": "VERIFIED ✓"
}`,
    },
  ];

  const state = {
    currency: "USD",
    catalog: { plans: [], addons: [] },
    cart: JSON.parse(localStorage.getItem("triagepay_cart") || "[]"),
    activeStage: 0,
  };

  function esc(v) {
    return String(v ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function toast(msg, kind = "ok") {
    const root = document.getElementById("toast-root");
    const d = document.createElement("div");
    d.className = `toast ${kind}`;
    d.textContent = msg;
    root.appendChild(d);
    setTimeout(() => d.remove(), 3400);
  }

  function saveCart() {
    localStorage.setItem("triagepay_cart", JSON.stringify(state.cart));
    const count = state.cart.reduce((s, item) => s + item.quantity, 0);
    document.getElementById("cart-count").textContent = count;
  }

  function formatMinor(minor, cur) {
    const syms = { USD: "$", INR: "₹", EUR: "€", GBP: "£" };
    return `${syms[cur] || cur + " "}${(minor / 100).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }

  function renderPipeline() {
    const bar = document.getElementById("pipeline-bar");
    bar.innerHTML = STAGES.map((s, idx) => `
      <div class="p-node ${idx === state.activeStage ? "active" : ""}" data-stage="${idx}">
        <div class="p-num">${s.num}</div>
        <div class="p-label">${s.label}</div>
        <div class="p-tag">${s.tag}</div>
      </div>
    `).join("");
    const active = STAGES[state.activeStage];
    document.getElementById("pipeline-detail").innerHTML = `
      <div>
        <h3 style="margin:0 0 8px;">${esc(active.title)}</h3>
        <p class="muted" style="margin:0;">${esc(active.desc)}</p>
      </div>
      <pre class="code">${esc(active.sample)}</pre>
    `;
    bar.querySelectorAll("[data-stage]").forEach((el) => {
      el.addEventListener("click", () => {
        state.activeStage = Number(el.dataset.stage);
        renderPipeline();
      });
    });
  }

  async function loadCatalog(currency = state.currency) {
    state.currency = currency;
    const res = await fetch(`/api/storefront/catalog?currency=${encodeURIComponent(currency)}`);
    state.catalog = await res.json();
    renderCatalog();
  }

  function findProduct(sku) {
    return [...state.catalog.plans, ...state.catalog.addons].find((p) => p.sku === sku);
  }

  function addToCart(sku) {
    const prod = findProduct(sku);
    if (!prod) return;
    const existing = state.cart.find((c) => c.sku === sku);
    if (existing) existing.quantity = Math.min(50, existing.quantity + 1);
    else state.cart.push({ sku, quantity: 1 });
    saveCart();
    toast(`Added "${prod.name}" to cart`);
  }

  function renderCatalog() {
    const plansGrid = document.getElementById("plans-grid");
    plansGrid.innerHTML = state.catalog.plans.map((p) => `
      <div class="price-card ${p.popular ? "popular" : ""}">
        ${p.popular ? `<div class="pop-badge">Most Popular</div>` : ""}
        <h3 style="margin:0;font-size:19px;">${esc(p.name)}</h3>
        <div class="dim mt-1">${esc(p.tagline)}</div>
        <div class="price-amount">${esc(p.amount_display)}</div>
        <div class="price-cycle">per month · sandbox test checkout</div>
        <ul class="feat-list">${p.features.map((f) => `<li>${esc(f)}</li>`).join("")}</ul>
        <div class="flex-gap">
          <button class="btn btn-primary btn-sm" style="flex:1;" data-buy="${esc(p.sku)}">Buy Now</button>
          <button class="btn btn-sm" data-add="${esc(p.sku)}">+ Cart</button>
        </div>
      </div>
    `).join("");

    const addonsGrid = document.getElementById("addons-grid");
    addonsGrid.innerHTML = state.catalog.addons.map((a) => `
      <div class="price-card">
        <h3 style="margin:0;font-size:16.5px;">${esc(a.name)}</h3>
        <div class="dim mt-1">${esc(a.tagline)}</div>
        <div class="price-amount" style="font-size:26px;">${esc(a.amount_display)}</div>
        <div class="price-cycle">one-time</div>
        <ul class="feat-list">${a.features.map((f) => `<li>${esc(f)}</li>`).join("")}</ul>
        <div class="flex-gap">
          <button class="btn btn-cyan btn-sm" style="flex:1;" data-buy="${esc(a.sku)}">Pay Now</button>
          <button class="btn btn-sm" data-add="${esc(a.sku)}">+ Cart</button>
        </div>
      </div>
    `).join("");

    document.querySelectorAll("[data-add]").forEach((b) => {
      b.addEventListener("click", () => addToCart(b.dataset.add));
    });
    document.querySelectorAll("[data-buy]").forEach((b) => {
      b.addEventListener("click", () => {
        state.cart = [{ sku: b.dataset.buy, quantity: 1 }];
        saveCart();
        openCartDrawer();
      });
    });
  }

  function openCartDrawer() {
    const root = document.getElementById("cart-root");
    const subtotal = state.cart.reduce((sum, line) => {
      const p = findProduct(line.sku);
      return sum + (p ? p.amount_minor * line.quantity : 0);
    }, 0);

    root.innerHTML = `
      <div class="backdrop" id="cart-bg">
        <div class="drawer">
          <div class="flex-gap" style="justify-content:space-between;margin-bottom:16px;">
            <h2 style="margin:0;font-size:19px;">Checkout Cart (${esc(state.currency)})</h2>
            <button class="btn btn-sm" id="cart-close">Close</button>
          </div>
          <div style="flex:1;">
            ${state.cart.length ? state.cart.map((line) => {
              const p = findProduct(line.sku);
              if (!p) return "";
              return `
                <div class="cart-item">
                  <div>
                    <strong>${esc(p.name)}</strong>
                    <div class="dim">${esc(p.amount_display)} each</div>
                  </div>
                  <div class="flex-gap">
                    <button class="qty-btn" data-qty="${esc(line.sku)}" data-delta="-1">−</button>
                    <span class="mono">${line.quantity}</span>
                    <button class="qty-btn" data-qty="${esc(line.sku)}" data-delta="1">+</button>
                  </div>
                </div>
              `;
            }).join("") : `<div class="muted" style="padding:24px 0;">Your cart is empty. Add a plan or add-on from Pricing.</div>`}
          </div>
          ${state.cart.length ? `
            <form id="cart-checkout-form" style="border-top:1px solid var(--border);padding-top:16px;">
              <div class="flex-gap" style="justify-content:space-between;margin-bottom:14px;">
                <span class="muted">Total due</span>
                <strong style="font-size:22px;">${esc(formatMinor(subtotal, state.currency))}</strong>
              </div>
              <div class="form-row"><label>Full Name</label><input id="ck-name" placeholder="Aria Sharma" /></div>
              <div class="form-row"><label>Receipt Email</label><input id="ck-email" type="email" required placeholder="buyer@company.com" /></div>
              <div class="form-row"><label>Sandbox Capture Mode</label>
                <select id="ck-cap">
                  <option value="automatic">Automatic capture (charge immediately)</option>
                  <option value="manual">Manual capture (authorization hold only)</option>
                </select>
              </div>
              <button type="submit" class="btn btn-primary btn-block" id="ck-go">Proceed to Hosted Checkout →</button>
              <div class="dim mt-1" style="text-align:center;">Secured by sandbox PaymentGateway · Idempotency-Key attached</div>
            </form>
          ` : ""}
        </div>
      </div>
    `;

    const close = () => { root.innerHTML = ""; };
    document.getElementById("cart-close").addEventListener("click", close);
    document.getElementById("cart-bg").addEventListener("click", (e) => { if (e.target.id === "cart-bg") close(); });
    root.querySelectorAll("[data-qty]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sku = btn.dataset.qty;
        const delta = Number(btn.dataset.delta);
        const line = state.cart.find((l) => l.sku === sku);
        if (!line) return;
        line.quantity += delta;
        if (line.quantity <= 0) state.cart = state.cart.filter((l) => l.sku !== sku);
        saveCart();
        openCartDrawer();
      });
    });

    document.getElementById("cart-checkout-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const go = document.getElementById("ck-go");
      go.disabled = true;
      go.textContent = "Creating Checkout Session...";
      try {
        const idempKey = `web_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
        const res = await fetch("/api/storefront/checkout", {
          method: "POST",
          headers: { "Content-Type": "application/json", "Idempotency-Key": idempKey },
          body: JSON.stringify({
            items: state.cart,
            currency: state.currency,
            customer_name: document.getElementById("ck-name").value.trim(),
            customer_email: document.getElementById("ck-email").value.trim(),
            capture_method: document.getElementById("ck-cap").value,
          }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data?.detail?.message || data?.detail || "Checkout failed");
        state.cart = [];
        saveCart();
        window.location.href = data.checkout_url;
      } catch (err) {
        toast(err.message, "err");
        go.disabled = false;
        go.textContent = "Proceed to Hosted Checkout →";
      }
    });
  }

  async function lookupOrder(piId) {
    const out = document.getElementById("order-result");
    if (!piId) return;
    out.innerHTML = `<div class="dim">Loading receipt...</div>`;
    try {
      const res = await fetch(`/api/storefront/orders/${encodeURIComponent(piId)}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data?.detail || "Order not found");
      const badgeCls = data.status === "succeeded" ? "ok"
        : ["requires_capture", "partially_refunded"].includes(data.status) ? "warn"
        : data.status === "failed" ? "err" : "cyan";
      out.innerHTML = `
        <div style="border:1px solid var(--border-hi);border-radius:12px;padding:18px;background:#0a101d;">
          <div class="flex-gap" style="justify-content:space-between;">
            <div>
              <code class="mono dim">${esc(data.id)}</code>
              <h3 style="margin:4px 0 0;">${esc(data.description)}</h3>
            </div>
            <span class="badge ${badgeCls}">${esc(data.status)}</span>
          </div>
          <div class="grid-3 mt-2" style="font-size:13px;">
            <div><span class="dim">Amount</span><br/><strong>${esc(data.amount_display)}</strong></div>
            <div><span class="dim">Refunded</span><br/><strong>${esc(data.amount_refunded_display)}</strong></div>
            <div><span class="dim">Payment Method</span><br/><strong>${esc(data.payment_method_summary)}</strong></div>
          </div>
          ${data.refunds?.length ? `<div class="mt-2 dim">Refunds: ${data.refunds.map((r) => `${esc(r.id)} (${esc(r.amount_display)})`).join(" · ")}</div>` : ""}
          <div class="flex-gap mt-3">
            ${["requires_payment_method", "requires_action", "failed"].includes(data.status) ? `<a class="btn btn-cyan btn-sm" href="${esc(data.checkout_url)}">Complete Payment →</a>` : ""}
            <button class="btn btn-sm" onclick="window.print()">Print Receipt</button>
            <button class="btn btn-sm" id="btn-dispute-order">Request Refund / Support</button>
          </div>
        </div>
      `;
      document.getElementById("btn-dispute-order")?.addEventListener("click", () => {
        document.getElementById("sup-pi").value = data.id;
        document.getElementById("sup-subject").value = `Refund / inquiry for ${data.id}`;
        document.getElementById("support").scrollIntoView({ behavior: "smooth" });
      });
    } catch (err) {
      out.innerHTML = `<div class="notice err">${esc(err.message)}</div>`;
    }
  }

  async function trackTicket(ticketId) {
    const out = document.getElementById("track-result");
    if (!ticketId) return;
    out.innerHTML = `<div class="dim">Checking ticket status...</div>`;
    try {
      const res = await fetch(`/api/storefront/support/${encodeURIComponent(ticketId)}`);
      const d = await res.json();
      if (!res.ok) throw new Error(d?.detail || "Ticket not found");
      const badgeCls = d.status === "completed" ? "ok" : d.status === "awaiting_approval" ? "warn" : "cyan";
      out.innerHTML = `
        <div style="border:1px solid var(--border);border-radius:10px;padding:14px;background:#0a101d;">
          <div class="flex-gap" style="justify-content:space-between;">
            <code class="mono">${esc(d.ticket_id)}</code>
            <span class="badge ${badgeCls}">${esc(d.status)}</span>
          </div>
          <div class="mt-1"><strong>${esc(d.subject)}</strong></div>
          <div class="dim mt-1">Stage: ${esc(d.current_stage)} · Domain: ${esc(d.domain_id)} · PII redacted: ${esc(d.redaction_count)}</div>
          ${d.resolution_summary ? `<div class="notice ok mt-2" style="margin-bottom:0;"><strong>Resolution:</strong> ${esc(d.resolution_summary)}</div>` : ""}
          ${d.reply_preview ? `<div class="dim mt-2">Latest draft update: ${esc(d.reply_preview)}</div>` : ""}
        </div>
      `;
    } catch (err) {
      out.innerHTML = `<div class="notice err">${esc(err.message)}</div>`;
    }
  }

  // Bind UI events
  document.getElementById("btn-open-cart").addEventListener("click", openCartDrawer);
  document.querySelectorAll(".cur-btn").forEach((b) => {
    b.addEventListener("click", () => {
      document.querySelectorAll(".cur-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      loadCatalog(b.dataset.cur);
    });
  });
  document.getElementById("btn-lookup-order").addEventListener("click", () => {
    lookupOrder(document.getElementById("order-lookup-id").value.trim());
  });
  document.getElementById("btn-try-sample-order").addEventListener("click", () => {
    document.getElementById("order-lookup-id").value = "pi_ref3003";
    lookupOrder("pi_ref3003");
  });
  document.getElementById("btn-track-ticket").addEventListener("click", () => {
    trackTicket(document.getElementById("track-ticket-id").value.trim());
  });
  document.getElementById("support-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = document.getElementById("sup-submit");
    const out = document.getElementById("sup-result");
    btn.disabled = true;
    btn.textContent = "Submitting...";
    try {
      const res = await fetch("/api/storefront/support", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          domain_id: document.getElementById("sup-domain").value,
          payment_intent_id: document.getElementById("sup-pi").value.trim(),
          name: document.getElementById("sup-name").value.trim(),
          email: document.getElementById("sup-email").value.trim(),
          subject: document.getElementById("sup-subject").value.trim(),
          message: document.getElementById("sup-message").value,
        }),
      });
      const d = await res.json();
      if (!res.ok) throw new Error(d?.detail || "Submission failed");
      out.innerHTML = `
        <div class="notice ${d.needs_llm_key ? "" : "ok"}">
          <strong>Ticket Created: <code class="mono">${esc(d.ticket_id)}</code></strong><br/>
          ${esc(d.customer_message)} (${esc(d.redaction_count)} sensitive item(s) redacted.)
        </div>
      `;
      document.getElementById("track-ticket-id").value = d.ticket_id;
      trackTicket(d.ticket_id);
      toast(`Ticket ${d.ticket_id} submitted!`);
    } catch (err) {
      out.innerHTML = `<div class="notice err">${esc(err.message)}</div>`;
    } finally {
      btn.disabled = false;
      btn.textContent = "Submit to Triage Agent";
    }
  });

  // Init
  saveCart();
  renderPipeline();
  loadCatalog("USD");

  const params = new URLSearchParams(window.location.search);
  const returnedPi = params.get("pi");
  if (returnedPi) {
    document.getElementById("order-lookup-id").value = returnedPi;
    lookupOrder(returnedPi);
    if (params.get("payment") === "success") {
      toast(`Payment ${returnedPi} confirmed!`);
    }
  }
})();
