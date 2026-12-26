from __future__ import annotations

import html
import json
import re
import sqlite3
from typing import Any

from app.gateway import service as gw
from app.llm import call_llm_json
from app.models import (
    DecisionOutput,
    PaymentIntentCreateRequest,
    PlanOutput,
    RefundRequest,
)
from app.security import redact_sensitive_data, sha256_hex, utc_now_iso

PRIORITY_RANK = {"P1": 1, "P2": 2, "P3": 3, "P4": 4}

_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"(?is)<(script|style).*?>.*?</\1>")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_URL_RE = re.compile(r"https?://[^\s<>\"')]+")
_REF_ID_RE = re.compile(r"\b(?:pi|cs|rf|evt|cus|ord|inv)_[A-Za-z0-9]{4,}\b", re.IGNORECASE)
_AMOUNT_RE = re.compile(r"(?:(\$|₹|€|£|USD|INR|EUR|GBP)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?))", re.IGNORECASE)

_URGENCY_KEYWORDS = [
    "urgent",
    "asap",
    "immediately",
    "outage",
    "production down",
    "503",
    "chargeback",
    "bank dispute",
    "fraud",
    "hacked",
    "unauthorized",
    "leaked",
    "api key",
    "stolen",
    "double charged",
    "charged twice",
    "duplicate charge",
    "all users affected",
]

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "have", "your", "about",
    "what", "when", "where", "which", "would", "could", "should", "there", "their",
    "into", "been", "were", "will", "just", "very", "also", "some", "more", "than",
    "please", "hello", "help", "need", "want", "issue", "problem", "account",
}


def load_domain(conn: sqlite3.Connection, domain_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
    if not row:
        raise ValueError(f"Domain '{domain_id}' not found")
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "categories": json.loads(row["categories_json"]),
        "allowed_actions": json.loads(row["allowed_actions_json"]),
        "policy": json.loads(row["policy_json"]),
        "system_instructions": row["system_instructions"],
        "enabled": bool(row["enabled"]),
    }


def load_domain_rules(conn: sqlite3.Connection, domain_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM domain_rules WHERE domain_id = ? AND enabled = 1 ORDER BY priority_order ASC, created_at ASC",
        (domain_id,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "description": r["description"],
            "conditions": json.loads(r["conditions_json"]),
            "effect": json.loads(r["effect_json"]),
            "priority_order": r["priority_order"],
        }
        for r in rows
    ]


def _clean_text_block(raw: str) -> str:
    txt = html.unescape(raw or "")
    txt = _SCRIPT_STYLE_RE.sub(" ", txt)
    txt = _TAG_RE.sub(" ", txt)
    txt = _CONTROL_RE.sub("", txt)
    txt = txt.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in txt.split("\n")]
    collapsed = "\n".join(line for line in lines if line)
    return collapsed.strip()


def _parse_amount_hint(sym: str, num_str: str) -> dict[str, Any]:
    currency_map = {"$": "USD", "₹": "INR", "€": "EUR", "£": "GBP"}
    cur = currency_map.get(sym, sym.upper())
    value = float(num_str.replace(",", ""))
    return {"raw": f"{sym}{num_str}", "currency": cur, "amount_minor": int(round(value * 100))}


def run_stage_clean(raw_input: dict[str, Any]) -> dict[str, Any]:
    clean_subject = _clean_text_block(str(raw_input.get("subject") or ""))
    clean_body = _clean_text_block(str(raw_input.get("body") or ""))

    clean_subject, subj_redactions = redact_sensitive_data(clean_subject)
    clean_body, body_redactions = redact_sensitive_data(clean_body)
    redactions = subj_redactions + body_redactions

    combined = f"{clean_subject}\n{clean_body}".strip()
    lower = combined.lower()

    emails = sorted(set(_EMAIL_RE.findall(combined)))
    if raw_input.get("sender_email"):
        se = str(raw_input["sender_email"]).strip().lower()
        if se and se not in [e.lower() for e in emails]:
            emails.insert(0, se)

    urls = sorted(set(_URL_RE.findall(combined)))
    refs = sorted(set(m.lower() for m in _REF_ID_RE.findall(combined)))
    payment_ids = [r for r in refs if r.startswith("pi_")]
    if raw_input.get("transaction_id"):
        tx = str(raw_input["transaction_id"]).strip()
        if tx and tx.lower() not in payment_ids:
            payment_ids.insert(0, tx)
    order_ids = [r for r in refs if r.startswith(("ord_", "inv_"))]
    refund_ids = [r for r in refs if r.startswith("rf_")]

    amounts = [_parse_amount_hint(m.group(1), m.group(2)) for m in _AMOUNT_RE.finditer(combined)]
    urgency_hits = [kw for kw in _URGENCY_KEYWORDS if kw in lower]

    non_ascii = sum(1 for ch in combined if ord(ch) > 127)
    script_hint = "latin" if non_ascii < max(5, len(combined) * 0.1) else "multilingual_unicode"

    fp_norm = re.sub(r"[^a-z0-9]+", " ", lower).strip()
    content_fingerprint = sha256_hex(fp_norm)[:24]

    return {
        "clean_subject": clean_subject,
        "clean_body": clean_body,
        "char_count_raw": len(str(raw_input.get("subject") or "")) + len(str(raw_input.get("body") or "")),
        "char_count_clean": len(combined),
        "redactions": redactions,
        "redaction_count": len(redactions),
        "entities": {
            "emails": emails,
            "urls": urls,
            "payment_ids": payment_ids,
            "order_ids": order_ids,
            "refund_ids": refund_ids,
            "amounts": amounts,
            "urgency_signals": urgency_hits,
        },
        "script_hint": script_hint,
        "content_fingerprint": content_fingerprint,
        "cleaned_at": utc_now_iso(),
    }


def run_stage_plan(
    *,
    domain: dict[str, Any],
    raw_input: dict[str, Any],
    clean_output: dict[str, Any],
    settings: dict[str, str],
    guidance: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    system_prompt = (
        "You are the PLAN stage of an enterprise automation triage agent.\n"
        f"Active Domain: {domain['name']} (id={domain['id']})\n"
        f"Domain Description: {domain['description']}\n"
        f"Domain Instructions: {domain['system_instructions']}\n"
        f"Valid Categories: {json.dumps(domain['categories'])}\n"
        f"Allowed Final Actions: {json.dumps(domain['allowed_actions'])}\n\n"
        "Available read-only context lookup tools for the next stage:\n"
        "- transaction_detail (target: pi_... payment intent id)\n"
        "- customer_payments (target: customer_id or email)\n"
        "- refund_history (target: customer_id, email, or pi_...)\n"
        "- similar_tickets (target: short keyword phrase)\n"
        "- domain_kb (target: search keywords for SOP/KB)\n"
        "- ledger_snapshot (target: currency or empty)\n"
        "- webhook_history (target: event type or empty)\n\n"
        "Output ONLY a valid JSON object matching this exact schema:\n"
        "{\n"
        '  "summary": "1-2 sentence summary",\n'
        '  "suspected_category": "one of valid categories",\n'
        '  "steps": [{"step": "...", "rationale": "...", "context_tool": "..."}],\n'
        '  "context_lookups": [{"tool": "transaction_detail|customer_payments|refund_history|similar_tickets|domain_kb|ledger_snapshot|webhook_history", "target": "...", "reason": "..."}],\n'
        '  "risk_hypotheses": ["..."]\n'
        "}"
    )

    user_payload = {
        "source": raw_input.get("source"),
        "sender_email": raw_input.get("sender_email"),
        "customer_id": raw_input.get("customer_id"),
        "transaction_id": raw_input.get("transaction_id"),
        "subject": clean_output["clean_subject"],
        "body": clean_output["clean_body"],
        "extracted_entities": clean_output["entities"],
        "redaction_count": clean_output["redaction_count"],
        "reviewer_guidance": guidance,
    }
    llm_res = call_llm_json(
        settings=settings,
        system_prompt=system_prompt,
        user_prompt=json.dumps(user_payload, ensure_ascii=False, indent=2),
        stage="plan",
    )
    validated = PlanOutput.model_validate(llm_res.data)
    llm_meta = {
        "provider": llm_res.provider,
        "model": llm_res.model,
        "prompt_tokens": llm_res.prompt_tokens,
        "completion_tokens": llm_res.completion_tokens,
        "latency_ms": llm_res.latency_ms,
    }
    plan_dict = validated.model_dump()
    plan_dict["llm_meta"] = llm_meta
    plan_dict["planned_at"] = utc_now_iso()
    return plan_dict, llm_meta


def _extract_keywords(text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9_]{3,}", text.lower())
    return {t for t in tokens if t not in _STOPWORDS}


def run_stage_check_context(
    conn: sqlite3.Connection,
    *,
    item_id: str,
    domain: dict[str, Any],
    raw_input: dict[str, Any],
    clean_output: dict[str, Any],
    plan_output: dict[str, Any],
    rules: list[dict[str, Any]],
) -> dict[str, Any]:
    entities = clean_output["entities"]
    text_blob = f"{clean_output['clean_subject']} {clean_output['clean_body']}"
    keywords = _extract_keywords(text_blob)

    lookups = list(plan_output.get("context_lookups") or [])
    requested_tools = {lk.get("tool") for lk in lookups}

    # Ensure key baseline checks always run even if the LLM omitted them
    if "domain_kb" not in requested_tools:
        lookups.append({"tool": "domain_kb", "target": clean_output["clean_subject"], "reason": "Mandatory policy check"})
    if "similar_tickets" not in requested_tools:
        lookups.append({"tool": "similar_tickets", "target": clean_output["content_fingerprint"], "reason": "Mandatory duplicate check"})
    if entities["payment_ids"] and "transaction_detail" not in requested_tools:
        lookups.append({"tool": "transaction_detail", "target": entities["payment_ids"][0], "reason": "Entity-linked payment"})
    if (raw_input.get("customer_id") or entities["emails"]) and "customer_payments" not in requested_tools:
        target = raw_input.get("customer_id") or entities["emails"][0]
        lookups.append({"tool": "customer_payments", "target": target, "reason": "Customer payment history"})

    results: dict[str, Any] = {
        "transactions": [],
        "customers": [],
        "refund_history": [],
        "kb_articles": [],
        "similar_tickets": [],
        "ledger_snapshot": None,
        "webhook_history": [],
        "executed_lookups": [],
    }
    seen_pi: set[str] = set()
    seen_cus: set[str] = set()

    for lk in lookups:
        tool = lk.get("tool")
        target = str(lk.get("target") or "").strip()
        results["executed_lookups"].append({"tool": tool, "target": target, "reason": lk.get("reason", "")})

        if tool == "transaction_detail":
            candidates = [target] if target.startswith("pi_") else []
            for pid in entities["payment_ids"]:
                if pid not in candidates:
                    candidates.append(pid)
            for pid in candidates:
                if pid in seen_pi:
                    continue
                row = conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pid,)).fetchone()
                if row:
                    seen_pi.add(pid)
                    pi_obj = gw.serialize_payment_intent(row, conn)
                    pi_obj["refunds"] = [
                        dict(r) for r in conn.execute("SELECT * FROM refunds WHERE payment_intent_id = ? ORDER BY created_at DESC", (pid,)).fetchall()
                    ]
                    pi_obj["events"] = [
                        {**dict(e), "detail": json.loads(e["detail_json"] or "{}")}
                        for e in conn.execute("SELECT * FROM payment_events WHERE payment_intent_id = ? ORDER BY created_at DESC LIMIT 6", (pid,)).fetchall()
                    ]
                    results["transactions"].append(pi_obj)

        elif tool == "customer_payments":
            cust_targets = []
            if target:
                cust_targets.append(target)
            if raw_input.get("customer_id"):
                cust_targets.append(str(raw_input["customer_id"]))
            if raw_input.get("sender_email"):
                cust_targets.append(str(raw_input["sender_email"]))
            cust_targets.extend(entities["emails"])
            for ct in cust_targets:
                row = conn.execute(
                    "SELECT * FROM customers WHERE id = ? OR lower(email) = ?",
                    (ct, ct.lower()),
                ).fetchone()
                if row and row["id"] not in seen_cus:
                    seen_cus.add(row["id"])
                    pis = [
                        gw.serialize_payment_intent(p, conn)
                        for p in conn.execute(
                            "SELECT * FROM payment_intents WHERE customer_id = ? OR lower(customer_email) = ? ORDER BY created_at DESC LIMIT 10",
                            (row["id"], row["email"].lower()),
                        ).fetchall()
                    ]
                    ref_cnt = conn.execute(
                        """
                        SELECT COUNT(*) AS c FROM refunds r
                        JOIN payment_intents p ON p.id = r.payment_intent_id
                        WHERE p.customer_id = ? OR lower(p.customer_email) = ?
                        """,
                        (row["id"], row["email"].lower()),
                    ).fetchone()["c"]
                    results["customers"].append({
                        **dict(row),
                        "refund_count": int(ref_cnt),
                        "recent_payments": pis,
                    })
                    for p in pis:
                        if p["id"] not in seen_pi:
                            seen_pi.add(p["id"])
                            results["transactions"].append(p)

        elif tool == "refund_history":
            rows = conn.execute(
                """
                SELECT r.*, p.customer_email, p.customer_id
                FROM refunds r
                JOIN payment_intents p ON p.id = r.payment_intent_id
                WHERE r.payment_intent_id = ? OR p.customer_id = ? OR lower(p.customer_email) = ?
                ORDER BY r.created_at DESC LIMIT 15
                """,
                (target, target, target.lower()),
            ).fetchall()
            if not rows and seen_cus:
                cids = list(seen_cus)
                placeholders = ",".join("?" for _ in cids)
                rows = conn.execute(
                    f"""
                    SELECT r.*, p.customer_email, p.customer_id
                    FROM refunds r
                    JOIN payment_intents p ON p.id = r.payment_intent_id
                    WHERE p.customer_id IN ({placeholders})
                    ORDER BY r.created_at DESC LIMIT 15
                    """,
                    cids,
                ).fetchall()
            existing_ids = {r["id"] for r in results["refund_history"]}
            for r in rows:
                if r["id"] not in existing_ids:
                    existing_ids.add(r["id"])
                    results["refund_history"].append(dict(r))

        elif tool == "ledger_snapshot":
            if results["ledger_snapshot"] is None:
                snap = gw.get_ledger_summary(conn)
                results["ledger_snapshot"] = {
                    "balanced": snap["balanced"],
                    "totals_by_currency": snap["totals_by_currency"],
                    "accounts": snap["accounts"],
                }

        elif tool == "webhook_history":
            if not results["webhook_history"]:
                rows = conn.execute(
                    "SELECT id, event_type, status, status_code, attempts, latency_ms, created_at FROM webhook_deliveries ORDER BY created_at DESC LIMIT 10"
                ).fetchall()
                results["webhook_history"] = [dict(r) for r in rows]

    # Always score KB articles for domain
    kb_rows = conn.execute("SELECT * FROM kb_articles WHERE domain_id = ?", (domain["id"],)).fetchall()
    scored_kb = []
    for k in kb_rows:
        tags = json.loads(k["tags_json"] or "[]")
        kb_tokens = _extract_keywords(f"{k['title']} {' '.join(tags)} {k['content']}")
        overlap = len(keywords & kb_tokens)
        scored_kb.append((overlap, {"id": k["id"], "title": k["title"], "tags": tags, "content": k["content"], "relevance_hits": overlap}))
    scored_kb.sort(key=lambda pair: pair[0], reverse=True)
    results["kb_articles"] = [item for score, item in scored_kb if score > 0 or len(scored_kb) <= 2][:4]

    # Always check similar / duplicate tickets
    past_rows = conn.execute(
        """
        SELECT id, subject, status, category, priority, content_fingerprint, created_at
        FROM triage_items WHERE id != ? AND domain_id = ?
        ORDER BY created_at DESC LIMIT 50
        """,
        (item_id, domain["id"]),
    ).fetchall()
    dup_matches = []
    for pr in past_rows:
        exact_fp = pr["content_fingerprint"] == clean_output["content_fingerprint"]
        sim_score = len(keywords & _extract_keywords(pr["subject"] or ""))
        if exact_fp or sim_score >= 2:
            dup_matches.append({
                "id": pr["id"],
                "subject": pr["subject"],
                "status": pr["status"],
                "category": pr["category"],
                "priority": pr["priority"],
                "exact_duplicate": exact_fp,
                "keyword_overlap": sim_score,
                "created_at": pr["created_at"],
            })
    results["similar_tickets"] = dup_matches[:5]

    # Compute summary metrics for deterministic policy rules
    primary_tx = results["transactions"][0] if results["transactions"] else None
    max_refund_count = max((c["refund_count"] for c in results["customers"]), default=0)
    max_tx_risk = max((int(t.get("risk_score") or 0) for t in results["transactions"]), default=0)
    metrics = {
        "transactions_found": len(results["transactions"]),
        "customers_found": len(results["customers"]),
        "customer_refund_count": max_refund_count,
        "has_duplicate_ticket": any(d["exact_duplicate"] for d in dup_matches),
        "primary_transaction_id": primary_tx["id"] if primary_tx else None,
        "primary_transaction_status": primary_tx["status"] if primary_tx else None,
        "primary_transaction_amount_minor": int(primary_tx["amount_minor"]) if primary_tx else 0,
        "primary_refundable_minor": int(primary_tx["amount_refundable_minor"]) if primary_tx else 0,
        "transaction_risk_score": max_tx_risk,
        "has_uncaptured_auth": any(t["status"] == "requires_capture" for t in results["transactions"]),
    }

    return {
        **results,
        "metrics": metrics,
        "active_rules_count": len(rules),
        "checked_at": utc_now_iso(),
    }


def _evaluate_rule_conditions(
    conditions: dict[str, Any],
    *,
    text_lower: str,
    decision: dict[str, Any],
    metrics: dict[str, Any],
) -> bool:
    if conditions.get("always") is True:
        return True
    action_type = (decision.get("recommended_action") or {}).get("type", "")
    action_params = (decision.get("recommended_action") or {}).get("parameters") or {}
    amount_minor = int(action_params.get("amount_minor") or metrics.get("primary_transaction_amount_minor") or 0)

    matched_any = False
    if "keyword_any" in conditions:
        kws = [str(k).lower() for k in conditions["keyword_any"]]
        if not any(kw in text_lower for kw in kws):
            return False
        matched_any = True
    if "action_in" in conditions:
        if action_type not in conditions["action_in"]:
            return False
        matched_any = True
    if "category_in" in conditions:
        if decision.get("category") not in conditions["category_in"]:
            return False
        matched_any = True
    if "priority_in" in conditions:
        if decision.get("priority") not in conditions["priority_in"]:
            return False
        matched_any = True
    if "amount_minor_gt" in conditions:
        if not (amount_minor > int(conditions["amount_minor_gt"])):
            return False
        matched_any = True
    if "amount_minor_gte" in conditions:
        if not (amount_minor >= int(conditions["amount_minor_gte"])):
            return False
        matched_any = True
    if "customer_refund_count_gte" in conditions:
        if not (int(metrics.get("customer_refund_count") or 0) >= int(conditions["customer_refund_count_gte"])):
            return False
        matched_any = True
    if "transaction_risk_gte" in conditions:
        if not (int(metrics.get("transaction_risk_score") or 0) >= int(conditions["transaction_risk_gte"])):
            return False
        matched_any = True
    return matched_any


def run_stage_decide(
    *,
    domain: dict[str, Any],
    raw_input: dict[str, Any],
    clean_output: dict[str, Any],
    plan_output: dict[str, Any],
    context_output: dict[str, Any],
    rules: list[dict[str, Any]],
    settings: dict[str, str],
    guidance: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    action_guides = {
        "refund_payment": '{"payment_intent_id": "pi_...", "amount_minor": 14900, "reason": "..."}',
        "void_payment": '{"payment_intent_id": "pi_...", "reason": "..."}',
        "capture_payment": '{"payment_intent_id": "pi_...", "amount_minor": 14900}',
        "create_payment_link": '{"amount_minor": 9900, "currency": "USD", "customer_email": "...", "description": "..."}',
        "assign_queue": '{"queue": "team-slug", "note": "..."}',
        "escalate": '{"queue": "escalation-team", "severity": "critical", "reason": "..."}',
        "draft_reply": '{"subject": "...", "body": "..."}',
        "request_info": '{"questions": ["..."]}',
        "send_webhook": '{"event_type": "triage.alert", "summary": "..."}',
        "close_resolved": '{"resolution": "..."}',
    }
    allowed_guides = {k: action_guides.get(k, "{}") for k in domain["allowed_actions"]}

    system_prompt = (
        "You are the DECIDE stage of an enterprise automation triage agent.\n"
        f"Active Domain: {domain['name']} (id={domain['id']})\n"
        f"Domain Instructions: {domain['system_instructions']}\n"
        f"Valid Categories: {json.dumps(domain['categories'])}\n"
        f"Allowed Actions & parameter shapes: {json.dumps(allowed_guides)}\n"
        "Use ONLY verified facts from gathered_context (never invent transaction IDs or balances).\n"
        "Output ONLY a valid JSON object matching this exact schema:\n"
        "{\n"
        '  "category": "one of valid categories",\n'
        '  "priority": "P1|P2|P3|P4",\n'
        '  "severity": "critical|high|medium|low",\n'
        '  "confidence": 0.0,\n'
        '  "risk_score": 0,\n'
        '  "recommended_action": {"type": "one of allowed actions", "parameters": {}},\n'
        '  "rationale": "concise evidence-backed reasoning",\n'
        '  "policy_citations": ["KB article title or rule"],\n'
        '  "customer_reply_draft": "polite actionable reply draft",\n'
        '  "alternatives": ["other considered options"]\n'
        "}"
    )

    compact_context = {
        "metrics": context_output["metrics"],
        "transactions": [
            {
                "id": t["id"],
                "status": t["status"],
                "amount_minor": t["amount_minor"],
                "amount_captured_minor": t["amount_captured_minor"],
                "amount_refunded_minor": t["amount_refunded_minor"],
                "amount_refundable_minor": t["amount_refundable_minor"],
                "currency": t["currency"],
                "description": t["description"],
                "risk_score": t["risk_score"],
                "failure_code": t.get("failure_code"),
                "failure_message": t.get("failure_message"),
                "customer_email": t.get("customer_email"),
            }
            for t in context_output["transactions"][:8]
        ],
        "customers": [
            {
                "id": c["id"],
                "email": c["email"],
                "name": c["name"],
                "risk_tier": c["risk_tier"],
                "refund_count": c["refund_count"],
                "notes": c["notes"],
            }
            for c in context_output["customers"][:3]
        ],
        "kb_articles": [{"title": k["title"], "content": k["content"]} for k in context_output["kb_articles"]],
        "similar_tickets": context_output["similar_tickets"],
        "rules_summary": [{"name": r["name"], "description": r["description"]} for r in rules],
    }

    user_payload = {
        "subject": clean_output["clean_subject"],
        "body": clean_output["clean_body"],
        "sender_email": raw_input.get("sender_email"),
        "plan_summary": plan_output.get("summary"),
        "risk_hypotheses": plan_output.get("risk_hypotheses"),
        "gathered_context": compact_context,
        "reviewer_guidance": guidance,
    }
    llm_res = call_llm_json(
        settings=settings,
        system_prompt=system_prompt,
        user_prompt=json.dumps(user_payload, ensure_ascii=False, indent=2),
        stage="decide",
    )
    validated = DecisionOutput.model_validate(llm_res.data)
    decision = validated.model_dump()

    # Deterministic policy & guardrail overlay (cannot be bypassed by the LLM)
    policy = domain["policy"]
    approval_reasons: list[str] = []
    guardrail_warnings: list[str] = []
    matched_rules: list[dict[str, Any]] = []

    action_type = decision["recommended_action"]["type"]
    action_params = decision["recommended_action"]["parameters"] or {}
    text_lower = f"{clean_output['clean_subject']} {clean_output['clean_body']}".lower()
    metrics = context_output["metrics"]

    if action_type not in domain["allowed_actions"]:
        guardrail_warnings.append(f"Recommended action '{action_type}' is not in allowed_actions for domain '{domain['id']}'.")
        approval_reasons.append(f"Disallowed action proposed: {action_type}")

    if not policy.get("auto_approve_enabled", False):
        approval_reasons.append(f"Domain '{domain['id']}' has auto-approve disabled")

    if action_type in (policy.get("require_human_for_actions") or []):
        approval_reasons.append(f"Action '{action_type}' always requires human approval in domain policy")

    min_conf = float(policy.get("min_auto_confidence", 0.9))
    if float(decision["confidence"]) < min_conf:
        approval_reasons.append(f"Confidence {decision['confidence']:.2f} below auto-approve minimum {min_conf:.2f}")

    max_risk = int(policy.get("max_auto_risk_score", 25))
    if int(decision["risk_score"]) > max_risk:
        approval_reasons.append(f"Risk score {decision['risk_score']} exceeds auto-approve maximum {max_risk}")

    if action_type == "refund_payment":
        req_amt = int(action_params.get("amount_minor") or 0)
        max_auto_ref = int(policy.get("max_auto_refund_minor", 0))
        if req_amt > max_auto_ref:
            approval_reasons.append(f"Refund amount {req_amt} exceeds auto-refund limit {max_auto_ref}")
        target_pi_id = str(action_params.get("payment_intent_id") or "")
        matched_tx = next((t for t in context_output["transactions"] if t["id"] == target_pi_id), None)
        if not matched_tx:
            guardrail_warnings.append(f"Target payment '{target_pi_id or '(missing)'}' was not found in gateway context.")
            approval_reasons.append("Refund target payment could not be verified in gateway")
        elif matched_tx["status"] not in ("succeeded", "partially_refunded"):
            guardrail_warnings.append(f"Payment {target_pi_id} is in status '{matched_tx['status']}' and cannot be refunded.")
            approval_reasons.append("Target payment is not in refundable status")
        elif req_amt > int(matched_tx["amount_refundable_minor"]):
            guardrail_warnings.append(
                f"Proposed refund ({req_amt}) exceeds refundable balance ({matched_tx['amount_refundable_minor']})."
            )
            approval_reasons.append("Refund amount exceeds remaining refundable balance")

    for rule in rules:
        if _evaluate_rule_conditions(rule["conditions"], text_lower=text_lower, decision=decision, metrics=metrics):
            eff = rule["effect"]
            matched_rules.append({"id": rule["id"], "name": rule["name"], "effect": eff})
            if eff.get("require_human_approval"):
                approval_reasons.append(eff.get("reason") or f"Rule '{rule['name']}' triggered")
            min_prio = eff.get("min_priority")
            if min_prio in PRIORITY_RANK and PRIORITY_RANK[min_prio] < PRIORITY_RANK[decision["priority"]]:
                decision["priority"] = min_prio

    dedup_reasons = list(dict.fromkeys(approval_reasons))
    approval_required = bool(dedup_reasons)

    llm_meta = {
        "provider": llm_res.provider,
        "model": llm_res.model,
        "prompt_tokens": llm_res.prompt_tokens,
        "completion_tokens": llm_res.completion_tokens,
        "latency_ms": llm_res.latency_ms,
    }
    decision.update({
        "approval_required": approval_required,
        "approval_reasons": dedup_reasons,
        "matched_rules": matched_rules,
        "guardrail_warnings": guardrail_warnings,
        "llm_meta": llm_meta,
        "decided_at": utc_now_iso(),
    })
    return decision, llm_meta


def run_stage_act(
    conn: sqlite3.Connection,
    *,
    item_id: str,
    domain: dict[str, Any],
    action: dict[str, Any],
    decide_output: dict[str, Any],
    raw_input: dict[str, Any],
    actor: str,
) -> dict[str, Any]:
    action_type = str(action.get("type") or "").strip()
    params = dict(action.get("parameters") or {})
    executed_at = utc_now_iso()

    try:
        if action_type == "refund_payment":
            pi_id = str(params.get("payment_intent_id") or raw_input.get("transaction_id") or "").strip()
            if not pi_id:
                raise gw.GatewayError("refund_payment requires payment_intent_id")
            amt = int(params["amount_minor"]) if params.get("amount_minor") is not None else None
            refund = gw.create_refund(
                conn,
                pi_id,
                RefundRequest(
                    amount_minor=amt,
                    reason=str(params.get("reason") or f"Triage refund ({item_id})"),
                    initiated_by=actor,
                    triage_item_id=item_id,
                ),
            )
            result = {
                "status": "succeeded",
                "action_type": action_type,
                "summary": f"Refunded {refund['amount_display']} on {pi_id} ({refund['id']})",
                "details": refund,
                "executed_at": executed_at,
            }

        elif action_type == "void_payment":
            pi_id = str(params.get("payment_intent_id") or raw_input.get("transaction_id") or "").strip()
            if not pi_id:
                raise gw.GatewayError("void_payment requires payment_intent_id")
            updated = gw.void_payment(
                conn,
                pi_id,
                actor=actor,
                reason=str(params.get("reason") or f"Triage void ({item_id})"),
            )
            result = {
                "status": "succeeded",
                "action_type": action_type,
                "summary": f"Voided payment intent {pi_id}",
                "details": updated,
                "executed_at": executed_at,
            }

        elif action_type == "capture_payment":
            pi_id = str(params.get("payment_intent_id") or raw_input.get("transaction_id") or "").strip()
            if not pi_id:
                raise gw.GatewayError("capture_payment requires payment_intent_id")
            amt = int(params["amount_minor"]) if params.get("amount_minor") is not None else None
            updated = gw.capture_payment(conn, pi_id, amount_minor=amt, actor=actor)
            result = {
                "status": "succeeded",
                "action_type": action_type,
                "summary": f"Captured {gw.format_minor(int(updated['amount_captured_minor']), updated['currency'])} on {pi_id}",
                "details": updated,
                "executed_at": executed_at,
            }

        elif action_type == "create_payment_link":
            amt = int(params.get("amount_minor") or 0)
            if amt <= 0:
                raise gw.GatewayError("create_payment_link requires positive amount_minor")
            pi = gw.create_payment_intent(
                conn,
                PaymentIntentCreateRequest(
                    amount_minor=amt,
                    currency=str(params.get("currency") or "USD").upper(),
                    customer_email=str(params.get("customer_email") or raw_input.get("sender_email") or ""),
                    customer_id=str(params.get("customer_id") or raw_input.get("customer_id") or ""),
                    description=str(params.get("description") or f"Retry link for triage {item_id}"),
                    metadata={"triage_item_id": item_id},
                ),
                actor=actor,
            )
            result = {
                "status": "succeeded",
                "action_type": action_type,
                "summary": f"Created payment link {pi['checkout_url']} for {pi['amount_display']}",
                "details": pi,
                "executed_at": executed_at,
            }

        elif action_type == "send_webhook":
            ev_type = str(params.get("event_type") or "triage.action.executed")
            deliveries = gw.dispatch_webhook_event(
                conn,
                ev_type,
                {
                    "triage_item_id": item_id,
                    "domain_id": domain["id"],
                    "category": decide_output.get("category"),
                    "priority": decide_output.get("priority"),
                    "summary": params.get("summary") or decide_output.get("rationale"),
                    "actor": actor,
                },
            )
            result = {
                "status": "succeeded",
                "action_type": action_type,
                "summary": f"Dispatched webhook '{ev_type}' to {len(deliveries)} endpoint(s)",
                "details": {"deliveries": deliveries},
                "executed_at": executed_at,
            }

        elif action_type in ("assign_queue", "escalate", "draft_reply", "request_info", "close_resolved"):
            queue = str(params.get("queue") or domain["policy"].get("default_queue") or "general-ops")
            reply = params.get("body") or decide_output.get("customer_reply_draft") or ""
            summary_map = {
                "assign_queue": f"Assigned item to queue '{queue}'",
                "escalate": f"Escalated to '{queue}' (severity={params.get('severity', decide_output.get('severity'))})",
                "draft_reply": f"Recorded outbound customer reply draft ({len(reply)} chars)",
                "request_info": f"Requested additional info ({len(params.get('questions') or [])} question(s))",
                "close_resolved": f"Closed as resolved: {params.get('resolution', 'completed')}",
            }
            deliveries = gw.dispatch_webhook_event(
                conn,
                "triage.action.executed",
                {
                    "triage_item_id": item_id,
                    "domain_id": domain["id"],
                    "action_type": action_type,
                    "queue": queue,
                    "parameters": params,
                    "actor": actor,
                },
            )
            result = {
                "status": "succeeded",
                "action_type": action_type,
                "summary": summary_map[action_type],
                "details": {"queue": queue, "parameters": params, "reply_draft": reply, "webhooks": deliveries},
                "executed_at": executed_at,
            }
        else:
            result = {
                "status": "failed",
                "action_type": action_type,
                "summary": f"Unsupported action type '{action_type}'",
                "details": {"parameters": params},
                "executed_at": executed_at,
            }
    except gw.GatewayError as exc:
        result = {
            "status": "failed",
            "action_type": action_type,
            "summary": f"Gateway error executing {action_type}: {exc.message}",
            "details": {"error_code": exc.code, "error": exc.message, "parameters": params},
            "executed_at": executed_at,
        }
    return result
