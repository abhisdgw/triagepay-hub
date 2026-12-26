from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.db import get_conn, get_runtime_settings
from app.gateway import service as gw
from app.models import PaymentIntentCreateRequest, TriageSubmitRequest
from app.pipeline import engine

router = APIRouter(prefix="/api/storefront", tags=["storefront"])

# Approximate sandbox display conversion multipliers from USD cents (integer math only)
CURRENCY_MULTIPLIERS: dict[str, tuple[int, int]] = {
    "USD": (100, 100),   # 1.00x
    "EUR": (92, 100),    # 0.92x
    "GBP": (79, 100),    # 0.79x
    "INR": (8350, 100),  # 83.50x
}

CATALOG_ITEMS: list[dict[str, Any]] = [
    {
        "sku": "plan_starter",
        "kind": "plan",
        "name": "Starter",
        "tagline": "For small teams automating ticket & refund intake.",
        "price_usd_minor": 2900,
        "billing_cycle": "month",
        "popular": False,
        "features": [
            "500 AI-triaged items / month",
            "2 configurable triage domains",
            "Built-in sandbox payment gateway",
            "PII & card auto-redaction in Clean stage",
            "Hash-chained immutable audit log",
        ],
    },
    {
        "sku": "plan_growth",
        "kind": "plan",
        "name": "Growth",
        "tagline": "Full 8-stage triage with policy gates & live payment links.",
        "price_usd_minor": 9900,
        "billing_cycle": "month",
        "popular": True,
        "features": [
            "5,000 AI-triaged items / month",
            "Unlimited domains, rules & KB articles",
            "Human approval queue with Modify & Approve",
            "Double-entry ledger & idempotency keys",
            "HMAC-SHA256 signed webhooks + retry",
        ],
    },
    {
        "sku": "plan_enterprise",
        "kind": "plan",
        "name": "Enterprise",
        "tagline": "High-scrutiny ops, SecOps triage & custom integrations.",
        "price_usd_minor": 29900,
        "billing_cycle": "month",
        "popular": False,
        "features": [
            "Unlimited triage runs & multi-region SLA",
            "Dual-approval rules for high-value refunds",
            "Multi-provider LLM routing (Gemini/OpenAI/Claude)",
            "Full CSV audit export & integrity verification",
            "Dedicated onboarding & custom action adapters",
        ],
    },
    {
        "sku": "addon_credits_10k",
        "kind": "addon",
        "name": "10,000 Triage Credits Pack",
        "tagline": "One-time capacity burst that never expires.",
        "price_usd_minor": 4900,
        "billing_cycle": "one_time",
        "popular": False,
        "features": ["+10,000 pipeline executions", "Works across all domains", "No monthly commitment"],
    },
    {
        "sku": "addon_compliance_pack",
        "kind": "addon",
        "name": "Compliance & Audit Pack",
        "tagline": "Pre-built SOC 2 / PCI redaction rules & policy templates.",
        "price_usd_minor": 14900,
        "billing_cycle": "one_time",
        "popular": False,
        "features": ["Pre-configured SecOps playbooks", "Chargeback response templates", "Audit export automation"],
    },
    {
        "sku": "addon_onboarding",
        "kind": "addon",
        "name": "Guided Setup & Rule Workshop",
        "tagline": "Hands-on domain modeling, KB ingestion & webhook wiring.",
        "price_usd_minor": 19900,
        "billing_cycle": "one_time",
        "popular": False,
        "features": ["Custom domain schema design", "LLM prompt tuning session", "Webhook HMAC integration check"],
    },
]

CATALOG_BY_SKU = {item["sku"]: item for item in CATALOG_ITEMS}


def _convert_minor(usd_minor: int, currency: str) -> int:
    num, den = CURRENCY_MULTIPLIERS.get(currency, (100, 100))
    raw = (usd_minor * num) // den
    if currency == "INR":
        # Round nicely to nearest ₹100 - 1 (e.g., 2499.00) or whole rupees
        rupees = max(99, ((raw // 100) + 50) // 100 * 100 - 1)
        return rupees * 100
    # Round nicely to end in .00 for clean SaaS pricing
    return max(100, (raw // 100) * 100)


class CartLine(BaseModel):
    sku: str
    quantity: int = Field(ge=1, le=50, default=1)


class StorefrontCheckoutRequest(BaseModel):
    items: list[CartLine] = Field(min_length=1, max_length=20)
    currency: Literal["USD", "INR", "EUR", "GBP"] = "USD"
    customer_email: str = Field(min_length=3, max_length=200)
    customer_name: str = Field(default="", max_length=120)
    capture_method: Literal["automatic", "manual"] = "automatic"


class StorefrontSupportRequest(BaseModel):
    domain_id: str = "billing"
    name: str = ""
    email: str = Field(min_length=3, max_length=200)
    payment_intent_id: str = ""
    subject: str = Field(min_length=3, max_length=240)
    message: str = Field(min_length=5, max_length=10000)


@router.get("/catalog")
def get_catalog(currency: str = "USD") -> dict[str, Any]:
    cur = currency.upper()
    if cur not in CURRENCY_MULTIPLIERS:
        cur = "USD"
    enriched = []
    for item in CATALOG_ITEMS:
        amt_minor = _convert_minor(item["price_usd_minor"], cur)
        enriched.append({
            **item,
            "currency": cur,
            "amount_minor": amt_minor,
            "amount_display": gw.format_minor(amt_minor, cur),
        })
    return {
        "currency": cur,
        "supported_currencies": list(CURRENCY_MULTIPLIERS.keys()),
        "plans": [i for i in enriched if i["kind"] == "plan"],
        "addons": [i for i in enriched if i["kind"] == "addon"],
    }


@router.post("/checkout")
def storefront_checkout(
    req: StorefrontCheckoutRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    path = "/api/storefront/checkout"
    payload = req.model_dump()
    cur = req.currency.upper()

    total_minor = 0
    line_details: list[dict[str, Any]] = []
    for line in req.items:
        prod = CATALOG_BY_SKU.get(line.sku)
        if not prod:
            raise HTTPException(status_code=400, detail=f"Unknown product SKU: {line.sku}")
        unit_minor = _convert_minor(prod["price_usd_minor"], cur)
        subtotal_minor = unit_minor * line.quantity
        total_minor += subtotal_minor
        line_details.append({
            "sku": prod["sku"],
            "name": prod["name"],
            "quantity": line.quantity,
            "unit_minor": unit_minor,
            "subtotal_minor": subtotal_minor,
        })

    summary_desc = ", ".join(f"{l['name']} x{l['quantity']}" if l["quantity"] > 1 else l["name"] for l in line_details)

    with get_conn() as conn:
        try:
            cached = gw.check_idempotency(conn, idempotency_key, "POST", path, payload)
            if cached is not None:
                status_code, body = cached
                return JSONResponse(status_code=status_code, content=body, headers={"X-Idempotency-Replayed": "true"})

            base_url = get_runtime_settings(conn).get("gateway_public_base_url", "http://127.0.0.1:8000").rstrip("/")
            pi = gw.create_payment_intent(
                conn,
                PaymentIntentCreateRequest(
                    amount_minor=total_minor,
                    currency=cur,
                    customer_email=req.customer_email.strip(),
                    customer_name=req.customer_name.strip(),
                    description=summary_desc,
                    capture_method=req.capture_method,
                    return_url=f"{base_url}/",
                    metadata={"source": "website_storefront", "line_items": line_details},
                ),
                actor="website:storefront",
            )
            result = {
                "payment_intent_id": pi["id"],
                "checkout_session_id": pi["checkout_session_id"],
                "checkout_url": pi["checkout_url"],
                "amount_minor": total_minor,
                "amount_display": pi["amount_display"],
                "currency": cur,
                "description": summary_desc,
                "line_items": line_details,
            }
            gw.save_idempotency(conn, idempotency_key, "POST", path, payload, 201, result)
            response.status_code = 201
            return result
        except gw.GatewayError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc


@router.get("/orders/{pi_id}")
def get_order_receipt(pi_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id.strip(),)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Order / payment not found")
        pi = gw.serialize_payment_intent(row, conn)
        refunds = [
            {
                "id": r["id"],
                "amount_display": gw.format_minor(int(r["amount_minor"]), r["currency"]),
                "reason": r["reason"],
                "status": r["status"],
                "created_at": r["created_at"],
            }
            for r in conn.execute("SELECT * FROM refunds WHERE payment_intent_id = ? ORDER BY created_at DESC", (pi["id"],)).fetchall()
        ]
        # Safe public receipt (no internal risk scores or metadata leaks)
        return {
            "id": pi["id"],
            "description": pi["description"],
            "status": pi["status"],
            "amount_display": pi["amount_display"],
            "amount_minor": pi["amount_minor"],
            "amount_captured_display": gw.format_minor(int(pi["amount_captured_minor"]), pi["currency"]),
            "amount_refunded_display": gw.format_minor(int(pi["amount_refunded_minor"]), pi["currency"]),
            "currency": pi["currency"],
            "capture_method": pi["capture_method"],
            "payment_method_summary": pi.get("payment_method_summary") or "Pending",
            "failure_message": pi.get("failure_message"),
            "checkout_url": pi["checkout_url"],
            "line_items": pi["metadata"].get("line_items", []),
            "refunds": refunds,
            "created_at": pi["created_at"],
            "updated_at": pi["updated_at"],
        }


@router.post("/support")
def submit_support_ticket(req: StorefrontSupportRequest) -> dict[str, Any]:
    with get_conn() as conn:
        # Fallback cleanly to billing if requested domain doesn't exist
        exists = conn.execute("SELECT id FROM domains WHERE id = ?", (req.domain_id,)).fetchone()
        domain_id = req.domain_id if exists else "billing"
        item = engine.submit_and_run(
            conn,
            TriageSubmitRequest(
                domain_id=domain_id,
                source="website_portal",
                sender_email=req.email.strip(),
                sender_name=req.name.strip(),
                transaction_id=req.payment_intent_id.strip(),
                subject=req.subject.strip(),
                body=req.message,
                metadata={"submitted_from": "public_website"},
            ),
            actor="customer:website",
        )
        return {
            "ticket_id": item["id"],
            "domain_id": item["domain_id"],
            "status": item["status"],
            "current_stage": item["current_stage"],
            "priority": item.get("priority"),
            "category": item.get("category"),
            "redaction_count": (item.get("clean_output") or {}).get("redaction_count", 0),
            "needs_llm_key": item["status"] == "llm_not_configured",
            "customer_message": (
                "Ticket received and sensitive data was auto-redacted. "
                "AI triage stages require an LLM API key configured in /dashboard Settings."
                if item["status"] == "llm_not_configured"
                else (
                    "Ticket triaged and queued for human review before final action."
                    if item["status"] == "awaiting_approval"
                    else f"Ticket status: {item['status']}."
                )
            ),
        }


@router.get("/support/{ticket_id}")
def track_support_ticket(ticket_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM triage_items WHERE id = ?", (ticket_id.strip(),)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Ticket not found")
        clean = json.loads(row["clean_output_json"]) if row["clean_output_json"] else {}
        decide = json.loads(row["decide_output_json"]) if row["decide_output_json"] else {}
        act = json.loads(row["act_output_json"]) if row["act_output_json"] else {}
        return {
            "ticket_id": row["id"],
            "subject": row["subject"],
            "domain_id": row["domain_id"],
            "status": row["status"],
            "current_stage": row["current_stage"],
            "priority": row["priority"],
            "category": row["category"],
            "redaction_count": clean.get("redaction_count", 0),
            "reply_preview": decide.get("customer_reply_draft", "") if row["status"] in ("completed", "awaiting_approval") else "",
            "resolution_summary": act.get("summary", "") if row["status"] == "completed" else "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
