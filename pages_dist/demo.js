(() => {
  const STAGES = [
    { num: "01", label: "Input", tag: "ingest", title: "01 · Input", desc: "Validates tickets, emails, or payment events across any configured domain and records the raw payload + SHA-256 hash.", sample: '{"domain_id":"billing","subject":"Charged twice","transaction_id":"pi_dup1001b"}' },
    { num: "02", label: "Clean", tag: "redact", title: "02 · Clean", desc: "Strips HTML/scripts, redacts Luhn-valid cards, CVVs, SSNs, passwords, and API keys before any LLM call.", sample: '[REDACTED_CARD:****0366] [REDACTED_CVV] [REDACTED_SECRET]' },
    { num: "03", label: "Plan", tag: "AI-first", title: "03 · Plan", desc: "LLM generates a structured investigation plan and chooses read-only context lookup tools.", sample: '{"suspected_category":"duplicate_charge","context_lookups":["customer_payments","domain_kb"]}' },
    { num: "04", label: "Context", tag: "verify", title: "04 · Check Context", desc: "Queries payment intents, refundable balances, refund history, KB SOPs, duplicate tickets, and ledger totals.", sample: '{"transactions_found":2,"primary_refundable_minor":14900}' },
    { num: "05", label: "Decide", tag: "AI + rules", title: "05 · Decide", desc: "LLM proposes priority, risk, action, and reply draft; deterministic policy rules enforce hard approval limits.", sample: '{"priority":"P1","recommended_action":"refund_payment","approval_required":true}' },
    { num: "06", label: "Approve", tag: "human", title: "06 · Human Approval", desc: "Operators Approve, Modify & Approve, Reject, or Re-run from Plan/Decide with reviewer guidance.", sample: '{"status":"modified_and_approved","reviewer":"billing_lead"}' },
    { num: "07", label: "Act", tag: "execute", title: "07 · Act", desc: "Executes gateway refunds, voids, captures, payment links, signed webhooks, or queue updates idempotently.", sample: '{"status":"succeeded","summary":"Refunded $149.00 on pi_dup1001b"}' },
    { num: "08", label: "Log", tag: "audit", title: "08 · Log", desc: "Appends every stage transition and action to an immutable SHA-256 hash-chained audit trail.", sample: '{"integrity":"VERIFIED ✓"}' },
  ];

  const PRODUCTS = [
    { sku: "plan_starter", kind: "plan", name: "Starter", tagline: "Automate ticket & refund intake.", usd: 2900, features: ["500 triaged items/mo", "2 custom domains", "Sandbox gateway", "PII auto-redaction"] },
    { sku: "plan_growth", kind: "plan", name: "Growth", tagline: "Full 8-stage triage with policy gates.", usd: 9900, popular: true, features: ["5,000 triaged items/mo", "Unlimited domains & rules", "Human approval queue", "Double-entry ledger & webhooks"] },
    { sku: "plan_enterprise", kind: "plan", name: "Enterprise", tagline: "High-scrutiny ops & SecOps triage.", usd: 29900, features: ["Unlimited volume", "Dual-approval rules", "Multi-provider LLM routing", "CSV audit export"] },
    { sku: "addon_credits", kind: "addon", name: "10,000 Triage Credits", tagline: "One-time burst pack.", usd: 4900, features: ["Never expires", "All domains"] },
    { sku: "addon_compliance", kind: "addon", name: "Compliance Audit Pack", tagline: "SOC 2 / PCI templates.", usd: 14900, features: ["SecOps playbooks", "Chargeback SOPs"] },
    { sku: "addon_onboarding", kind: "addon", name: "Guided Setup Workshop", tagline: "Custom rules & webhooks.", usd: 19900, features: ["Domain design", "Prompt tuning"] },
  ];

  const MULT = { USD: [1, "$"], INR: [83.5, "₹"], EUR: [0.92, "€"], GBP: [0.79, "£"] };
  let cur = "USD";
  let stageIdx = 0;
  let cart = [];

  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const minor = (usd) => {
    const val = (usd / 100) * MULT[cur][0];
    return cur === "INR" ? (Math.round(val / 100) * 100 - 1) * 100 : Math.round(val) * 100;
  };
  const fmt = (m) => `${MULT[cur][1]}${(m / 100).toLocaleString(undefined, { minimumFractionDigits: 2 })}`;

  function renderPipeline() {
    document.getElementById("pipeline-bar").innerHTML = STAGES.map((s, i) => `
      <div class="p-node ${i === stageIdx ? "active" : ""}" data-s="${i}">
        <div class="p-num">${s.num}</div><div class="p-label">${s.label}</div><div class="p-tag">${s.tag}</div>
      </div>`).join("");
    const a = STAGES[stageIdx];
    document.getElementById("pipeline-detail").innerHTML = `<div><h3 style="margin:0 0 8px;">${esc(a.title)}</h3><p class="muted" style="margin:0;">${esc(a.desc)}</p></div><pre class="code">${esc(a.sample)}</pre>`;
    document.querySelectorAll("[data-s]").forEach((el) => el.addEventListener("click", () => { stageIdx = Number(el.dataset.s); renderPipeline(); }));
  }

  function renderCatalog() {
    const card = (p, cls) => `
      <div class="price-card ${p.popular ? "popular" : ""}">
        ${p.popular ? `<div class="pop-badge">Most Popular</div>` : ""}
        <h3 style="margin:0;">${esc(p.name)}</h3><div class="dim mt-1">${esc(p.tagline)}</div>
        <div class="price-amount" style="${p.kind === "addon" ? "font-size:26px;" : ""}">${esc(fmt(minor(p.usd)))}</div>
        <div class="price-cycle">${p.kind === "plan" ? "per month" : "one-time"} · preview</div>
        <ul class="feat-list">${p.features.map((f) => `<li>${esc(f)}</li>`).join("")}</ul>
        <div class="flex-gap">
          <button class="btn ${cls} btn-sm" style="flex:1;" data-buy="${p.sku}">Buy Now</button>
          <button class="btn btn-sm" data-add="${p.sku}">+ Cart</button>
        </div>
      </div>`;
    document.getElementById("plans-grid").innerHTML = PRODUCTS.filter((p) => p.kind === "plan").map((p) => card(p, "btn-primary")).join("");
    document.getElementById("addons-grid").innerHTML = PRODUCTS.filter((p) => p.kind === "addon").map((p) => card(p, "btn-cyan")).join("");
    document.querySelectorAll("[data-add]").forEach((b) => b.addEventListener("click", () => {
      const f = cart.find((x) => x.sku === b.dataset.add);
      if (f) f.qty++; else cart.push({ sku: b.dataset.add, qty: 1 });
      updateCartCount();
    }));
    document.querySelectorAll("[data-buy]").forEach((b) => b.addEventListener("click", () => {
      cart = [{ sku: b.dataset.buy, qty: 1 }];
      updateCartCount();
      openCart();
    }));
  }

  const updateCartCount = () => { document.getElementById("cart-count").textContent = cart.reduce((s, x) => s + x.qty, 0); };

  function openCart() {
    const total = cart.reduce((s, l) => s + minor(PRODUCTS.find((p) => p.sku === l.sku).usd) * l.qty, 0);
    const root = document.getElementById("cart-root");
    root.innerHTML = `
      <div class="backdrop" id="cbg"><div class="drawer">
        <div class="flex-gap" style="justify-content:space-between;margin-bottom:14px;"><h2 style="margin:0;">Cart (${cur})</h2><button class="btn btn-sm" id="cc">Close</button></div>
        <div style="flex:1;">${cart.length ? cart.map((l) => {
          const p = PRODUCTS.find((x) => x.sku === l.sku);
          return `<div class="cart-item"><div><strong>${esc(p.name)}</strong><div class="dim">${esc(fmt(minor(p.usd)))} × ${l.qty}</div></div><button class="qty-btn" data-rm="${l.sku}">×</button></div>`;
        }).join("") : '<p class="muted">Cart is empty.</p>'}</div>
        ${cart.length ? `<form id="cf"><div class="flex-gap" style="justify-content:space-between;margin-bottom:12px;"><span>Total</span><strong>${esc(fmt(total))}</strong></div>
          <div class="form-row"><label>Email</label><input id="ce" type="email" required value="buyer@example.com" /></div>
          <button class="btn btn-primary btn-block" type="submit">Proceed to Checkout →</button></form>` : ""}
      </div></div>`;
    document.getElementById("cc").addEventListener("click", () => root.innerHTML = "");
    document.getElementById("cbg").addEventListener("click", (e) => { if (e.target.id === "cbg") root.innerHTML = ""; });
    root.querySelectorAll("[data-rm]").forEach((b) => b.addEventListener("click", () => { cart = cart.filter((x) => x.sku !== b.dataset.rm); updateCartCount(); openCart(); }));
    document.getElementById("cf")?.addEventListener("submit", (e) => {
      e.preventDefault();
      const desc = cart.map((l) => PRODUCTS.find((x) => x.sku === l.sku).name + (l.qty > 1 ? ` x${l.qty}` : "")).join(", ");
      sessionStorage.setItem("tp_demo_checkout", JSON.stringify({ desc, amountDisplay: fmt(total), currency: cur, email: document.getElementById("ce").value, pi: "pi_demo_" + Math.random().toString(36).slice(2, 10) }));
      window.location.href = "./checkout.html";
    });
  }

  function runClean() {
    let t = document.getElementById("raw-clean-input").value || "";
    t = t.replace(/<[^>]+>/g, " ").replace(/[ \t]+/g, " ");
    t = t.replace(/\b(?:\d[ -]?){13,19}\b/g, (m) => `[REDACTED_CARD:****${m.replace(/\D/g, "").slice(-4)}]`);
    t = t.replace(/\b(cvv|cvc)\s*[:=#]?\s*\d{3,4}\b/gi, "$1: [REDACTED_CVV]");
    t = t.replace(/\b(?:sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,})\b/g, "[REDACTED_SECRET]");
    document.getElementById("clean-preview-out").textContent = t.trim();
  }

  document.getElementById("btn-open-cart").addEventListener("click", openCart);
  document.getElementById("btn-run-clean").addEventListener("click", runClean);
  document.querySelectorAll(".cur-btn").forEach((b) => b.addEventListener("click", () => {
    document.querySelectorAll(".cur-btn").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    cur = b.dataset.cur;
    renderCatalog();
  }));
  renderPipeline();
  renderCatalog();
  runClean();
})();
