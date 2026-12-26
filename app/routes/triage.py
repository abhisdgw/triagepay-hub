from __future__ import annotations

from typing import Any
from fastapi import APIRouter, HTTPException

from app.db import get_conn
from app.models import ApprovalDecisionRequest, RerunRequest, TriageSubmitRequest
from app.pipeline import engine

router = APIRouter(prefix="/api/triage", tags=["triage"])

SAMPLE_TEMPLATES = [
    {
        "label": "Duplicate Charge + Raw Card PII",
        "domain_id": "billing",
        "source": "email",
        "sender_email": "aria.sharma@acme.example",
        "customer_id": "cus_aria",
        "transaction_id": "pi_dup1001b",
        "subject": "URGENT: Charged twice for Pro Annual Seat Add-on ($149.00)",
        "body": (
            "<p>Hi team,</p>"
            "<p>I was <b>charged twice</b> ($149.00 each) for our Pro Annual Seat Add-on! "
            "Payment IDs look like pi_dup1001a and pi_dup1001b (order ord_8821).</p>"
            "<p>My card is 4532 0151 1283 0366 CVV: 842 just in case you need it. "
            "Please refund the duplicate charge right away or I may have to file a bank dispute.</p>"
        ),
    },
    {
        "label": "Failed Checkout (Retry Link)",
        "domain_id": "billing",
        "source": "support_form",
        "sender_email": "liam.brooks@startup.example",
        "customer_id": "cus_liam",
        "transaction_id": "pi_fail4004",
        "subject": "Growth Plan Upgrade failed ($99.00)",
        "body": (
            "Hello, my payment pi_fail4004 for $99.00 failed during checkout (ord_9512). "
            "Can you check what happened and send me a fresh payment link so I can retry with another card or UPI?"
        ),
    },
    {
        "label": "High-Risk Uncaptured Auth (SecOps)",
        "domain_id": "security",
        "source": "payment_event",
        "sender_email": "fastbuyer99@temp-mail.example",
        "customer_id": "cus_shadow",
        "transaction_id": "pi_auth5005",
        "subject": "Suspicious $1,200 manual auth with IP mismatch",
        "body": (
            "Automated risk alert: Uncaptured authorization pi_auth5005 ($1,200.00) flagged for card testing "
            "and IP mismatch. Possible stolen card. Please review whether to void_payment and escalate."
        ),
    },
    {
        "label": "API Key Leak + Production 503",
        "domain_id": "support",
        "source": "chat",
        "sender_email": "ops@customer.example",
        "customer_id": "",
        "transaction_id": "",
        "subject": "503 errors affecting all users + pasted key by mistake",
        "body": (
            "Urgent! Our production dashboard is returning 503 outage errors for all users affected in EU-west. "
            "Also I accidentally pasted my bearer sk-proj-9a8b7c6d5e4f3g2h1j0k here in a log snippet."
        ),
    },
]


@router.get("/samples")
def get_samples() -> list[dict[str, Any]]:
    return SAMPLE_TEMPLATES


@router.get("/items")
def list_items(status: str = "", domain_id: str = "", q: str = "") -> list[dict[str, Any]]:
    with get_conn() as conn:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if domain_id:
            clauses.append("domain_id = ?")
            params.append(domain_id)
        if q:
            like = f"%{q.strip()}%"
            clauses.append("(id LIKE ? OR subject LIKE ? OR sender_email LIKE ? OR category LIKE ?)")
            params.extend([like, like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(f"SELECT * FROM triage_items {where} ORDER BY created_at DESC, rowid DESC", params).fetchall()
        return [engine.serialize_triage_item(r, conn=None) for r in rows]


@router.get("/approvals/pending")
def list_pending_approvals() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM triage_items WHERE status = 'awaiting_approval' ORDER BY updated_at ASC"
        ).fetchall()
        return [engine.serialize_triage_item(r, conn=conn) for r in rows]


@router.get("/items/{item_id}")
def get_item(item_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Triage item not found")
        return engine.serialize_triage_item(row, conn=conn)


@router.post("/items")
def submit_item(req: TriageSubmitRequest) -> dict[str, Any]:
    with get_conn() as conn:
        try:
            return engine.submit_and_run(conn, req, actor="operator")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/items/{item_id}/approve")
def approve_item(item_id: str, req: ApprovalDecisionRequest) -> dict[str, Any]:
    with get_conn() as conn:
        try:
            return engine.apply_human_approval(conn, item_id, req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/items/{item_id}/rerun")
def rerun_item(item_id: str, req: RerunRequest) -> dict[str, Any]:
    with get_conn() as conn:
        try:
            return engine.rerun_item(conn, item_id, req)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/items/{item_id}")
def delete_item(item_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM triage_items WHERE id = ?", (item_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Triage item not found")
        return {"deleted": True, "id": item_id}
