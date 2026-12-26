from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from app.db import get_conn, get_runtime_settings
from app.gateway import service as gw
from app.models import (
    CaptureRequest,
    CheckoutPayRequest,
    PaymentIntentCreateRequest,
    RefundRequest,
    TriageSubmitRequest,
    WebhookEndpointCreateRequest,
    WebhookVerifyRequest,
)
from app.pipeline.engine import submit_and_run
from app.security import new_id, utc_now_iso, verify_webhook_signature

router = APIRouter(tags=["gateway"])
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def _handle_gw_error(exc: gw.GatewayError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message})


@router.get("/checkout/{session_id}", response_class=HTMLResponse)
def hosted_checkout_page(session_id: str) -> HTMLResponse:
    checkout_file = STATIC_DIR / "checkout.html"
    if not checkout_file.exists():
        return HTMLResponse("<h1>Checkout UI not found</h1>", status_code=404)
    return HTMLResponse(checkout_file.read_text(encoding="utf-8"))


@router.get("/api/gateway/overview")
def gateway_overview() -> dict[str, Any]:
    with get_conn() as conn:
        counts = {
            r["status"]: r["c"]
            for r in conn.execute("SELECT status, COUNT(*) AS c FROM payment_intents GROUP BY status").fetchall()
        }
        ledger = gw.get_ledger_summary(conn)
        vol_rows = conn.execute(
            """
            SELECT currency,
                   SUM(amount_captured_minor) AS captured_minor,
                   SUM(amount_refunded_minor) AS refunded_minor,
                   SUM(platform_fee_minor) AS fees_minor
            FROM payment_intents
            GROUP BY currency
            """
        ).fetchall()
        volumes = [
            {
                "currency": r["currency"],
                "captured_minor": int(r["captured_minor"] or 0),
                "captured_display": gw.format_minor(int(r["captured_minor"] or 0), r["currency"]),
                "refunded_minor": int(r["refunded_minor"] or 0),
                "refunded_display": gw.format_minor(int(r["refunded_minor"] or 0), r["currency"]),
                "fees_minor": int(r["fees_minor"] or 0),
                "fees_display": gw.format_minor(int(r["fees_minor"] or 0), r["currency"]),
            }
            for r in vol_rows
        ]
        wh_total = conn.execute("SELECT COUNT(*) AS c FROM webhook_deliveries").fetchone()["c"]
        wh_ok = conn.execute("SELECT COUNT(*) AS c FROM webhook_deliveries WHERE status='succeeded'").fetchone()["c"]
        return {
            "status_counts": counts,
            "volumes": volumes,
            "ledger_balanced": ledger["balanced"],
            "webhooks_total": int(wh_total),
            "webhooks_succeeded": int(wh_ok),
            "customer_count": int(conn.execute("SELECT COUNT(*) AS c FROM customers").fetchone()["c"]),
        }


@router.get("/api/gateway/customers")
def list_customers() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT c.*,
                   (SELECT COUNT(*) FROM payment_intents p WHERE p.customer_id = c.id) AS payment_count,
                   (SELECT COUNT(*) FROM refunds r JOIN payment_intents p ON p.id = r.payment_intent_id WHERE p.customer_id = c.id) AS refund_count
            FROM customers c ORDER BY c.created_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]


@router.get("/api/gateway/payment-intents")
def list_payment_intents(status: str = "", customer_id: str = "", q: str = "") -> list[dict[str, Any]]:
    with get_conn() as conn:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if customer_id:
            clauses.append("customer_id = ?")
            params.append(customer_id)
        if q:
            like = f"%{q.strip()}%"
            clauses.append("(id LIKE ? OR customer_email LIKE ? OR description LIKE ?)")
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(f"SELECT * FROM payment_intents {where} ORDER BY created_at DESC, rowid DESC", params).fetchall()
        return [gw.serialize_payment_intent(r, conn) for r in rows]


@router.post("/api/gateway/payment-intents")
def api_create_payment_intent(
    req: PaymentIntentCreateRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    path = "/api/gateway/payment-intents"
    payload = req.model_dump()
    with get_conn() as conn:
        try:
            cached = gw.check_idempotency(conn, idempotency_key, "POST", path, payload)
            if cached is not None:
                status_code, body = cached
                return JSONResponse(status_code=status_code, content=body, headers={"X-Idempotency-Replayed": "true"})
            pi = gw.create_payment_intent(conn, req, actor="api")
            gw.save_idempotency(conn, idempotency_key, "POST", path, payload, 201, pi)
            response.status_code = 201
            return pi
        except gw.GatewayError as exc:
            raise _handle_gw_error(exc) from exc


@router.get("/api/gateway/payment-intents/{pi_id}")
def get_payment_intent(pi_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Payment intent not found")
        pi = gw.serialize_payment_intent(row, conn)
        pi["events"] = [
            {**dict(e), "detail": json.loads(e["detail_json"] or "{}")}
            for e in conn.execute("SELECT * FROM payment_events WHERE payment_intent_id = ? ORDER BY created_at DESC", (pi_id,)).fetchall()
        ]
        pi["refunds"] = [
            {**dict(r), "amount_display": gw.format_minor(int(r["amount_minor"]), r["currency"])}
            for r in conn.execute("SELECT * FROM refunds WHERE payment_intent_id = ? ORDER BY created_at DESC", (pi_id,)).fetchall()
        ]
        return pi


@router.get("/api/gateway/checkout/{session_id}")
def get_checkout_session(session_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM payment_intents WHERE checkout_session_id = ?", (session_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Checkout session not found")
        return gw.serialize_payment_intent(row, conn)


@router.post("/api/gateway/checkout/{session_id}/pay")
def pay_checkout_session(session_id: str, req: CheckoutPayRequest) -> dict[str, Any]:
    with get_conn() as conn:
        try:
            result = gw.process_checkout_payment(conn, session_id, req)
            if result.get("result") == "failed":
                settings = get_runtime_settings(conn)
                if settings.get("auto_triage_failed_payments", "false").lower() == "true":
                    pi = result["payment_intent"]
                    triage_res = submit_and_run(
                        conn,
                        TriageSubmitRequest(
                            domain_id="billing",
                            source="payment_event",
                            subject=f"Auto-flagged failed payment {pi['id']} ({result['failure_code']})",
                            body=(
                                f"Automated payment failure webhook received for {pi['id']} "
                                f"({pi['amount_display']}). Failure code: {result['failure_code']}. "
                                f"Message: {result['failure_message']}. Risk score: {pi['risk_score']}."
                            ),
                            sender_email=pi.get("customer_email") or "",
                            customer_id=pi.get("customer_id") or "",
                            transaction_id=pi["id"],
                        ),
                        actor="gateway:auto_triage",
                    )
                    result["auto_triage_item_id"] = triage_res["id"]
                    result["auto_triage_status"] = triage_res["status"]
            return result
        except gw.GatewayError as exc:
            raise _handle_gw_error(exc) from exc


@router.post("/api/gateway/payment-intents/{pi_id}/capture")
def api_capture_payment(
    pi_id: str,
    req: CaptureRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    path = f"/api/gateway/payment-intents/{pi_id}/capture"
    payload = req.model_dump()
    with get_conn() as conn:
        try:
            cached = gw.check_idempotency(conn, idempotency_key, "POST", path, payload)
            if cached is not None:
                status_code, body = cached
                return JSONResponse(status_code=status_code, content=body, headers={"X-Idempotency-Replayed": "true"})
            updated = gw.capture_payment(conn, pi_id, amount_minor=req.amount_minor, actor="dashboard")
            gw.save_idempotency(conn, idempotency_key, "POST", path, payload, 200, updated)
            return updated
        except gw.GatewayError as exc:
            raise _handle_gw_error(exc) from exc


@router.post("/api/gateway/payment-intents/{pi_id}/void")
def api_void_payment(
    pi_id: str,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    path = f"/api/gateway/payment-intents/{pi_id}/void"
    payload: dict[str, Any] = {"pi_id": pi_id}
    with get_conn() as conn:
        try:
            cached = gw.check_idempotency(conn, idempotency_key, "POST", path, payload)
            if cached is not None:
                status_code, body = cached
                return JSONResponse(status_code=status_code, content=body, headers={"X-Idempotency-Replayed": "true"})
            updated = gw.void_payment(conn, pi_id, actor="dashboard")
            gw.save_idempotency(conn, idempotency_key, "POST", path, payload, 200, updated)
            return updated
        except gw.GatewayError as exc:
            raise _handle_gw_error(exc) from exc


@router.post("/api/gateway/payment-intents/{pi_id}/refund")
def api_refund_payment(
    pi_id: str,
    req: RefundRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> Any:
    path = f"/api/gateway/payment-intents/{pi_id}/refund"
    payload = req.model_dump()
    with get_conn() as conn:
        try:
            cached = gw.check_idempotency(conn, idempotency_key, "POST", path, payload)
            if cached is not None:
                status_code, body = cached
                return JSONResponse(status_code=status_code, content=body, headers={"X-Idempotency-Replayed": "true"})
            refund = gw.create_refund(conn, pi_id, req)
            gw.save_idempotency(conn, idempotency_key, "POST", path, payload, 200, refund)
            return refund
        except gw.GatewayError as exc:
            raise _handle_gw_error(exc) from exc


@router.post("/api/gateway/payment-intents/{pi_id}/send-to-triage")
def send_payment_to_triage(pi_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Payment intent not found")
        pi = gw.serialize_payment_intent(row, conn)
        domain_id = "security" if int(pi["risk_score"]) >= 70 else "billing"
        item = submit_and_run(
            conn,
            TriageSubmitRequest(
                domain_id=domain_id,
                source="payment_event",
                subject=f"Gateway review: {pi['id']} ({pi['status']}, {pi['amount_display']})",
                body=(
                    f"Payment {pi['id']} for {pi['customer_email'] or 'unknown customer'} "
                    f"is in status '{pi['status']}' for {pi['amount_display']} "
                    f"(risk_score={pi['risk_score']}, failure_code={pi.get('failure_code') or 'none'}). "
                    f"Description: {pi['description']}. Please triage and recommend next action."
                ),
                sender_email=pi.get("customer_email") or "",
                customer_id=pi.get("customer_id") or "",
                transaction_id=pi["id"],
            ),
            actor="gateway:manual_escalate",
        )
        return item


@router.get("/api/gateway/refunds")
def list_refunds() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT r.*, p.customer_email, p.description
            FROM refunds r
            JOIN payment_intents p ON p.id = r.payment_intent_id
            ORDER BY r.created_at DESC
            """
        ).fetchall()
        return [{**dict(r), "amount_display": gw.format_minor(int(r["amount_minor"]), r["currency"])} for r in rows]


@router.get("/api/gateway/ledger")
def ledger_summary() -> dict[str, Any]:
    with get_conn() as conn:
        return gw.get_ledger_summary(conn)


@router.get("/api/gateway/webhooks")
def list_webhooks() -> dict[str, Any]:
    with get_conn() as conn:
        endpoints = [
            {**dict(e), "events": json.loads(e["events_json"] or '["*"]'), "enabled": bool(e["enabled"])}
            for e in conn.execute("SELECT * FROM webhook_endpoints ORDER BY created_at DESC").fetchall()
        ]
        for e in endpoints:
            e.pop("events_json", None)
        deliveries = [
            dict(d)
            for d in conn.execute("SELECT * FROM webhook_deliveries ORDER BY created_at DESC LIMIT 80").fetchall()
        ]
        inbox = [
            {**dict(i), "verified": bool(i["verified"]) if i["verified"] is not None else None}
            for i in conn.execute("SELECT * FROM local_webhook_inbox ORDER BY received_at DESC LIMIT 50").fetchall()
        ]
        return {"endpoints": endpoints, "deliveries": deliveries, "local_inbox": inbox}


@router.post("/api/gateway/webhooks/endpoints")
def api_create_webhook_endpoint(req: WebhookEndpointCreateRequest) -> dict[str, Any]:
    with get_conn() as conn:
        return gw.create_webhook_endpoint(conn, req)


@router.delete("/api/gateway/webhooks/endpoints/{endpoint_id}")
def api_delete_webhook_endpoint(endpoint_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM webhook_endpoints WHERE id = ?", (endpoint_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Endpoint not found")
        return {"deleted": True, "id": endpoint_id}


@router.post("/api/gateway/webhooks/deliveries/{delivery_id}/retry")
def api_retry_delivery(delivery_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        try:
            return gw.retry_webhook_delivery(conn, delivery_id)
        except gw.GatewayError as exc:
            raise _handle_gw_error(exc) from exc


@router.post("/api/gateway/webhooks/test-fire")
def api_test_fire_webhook() -> dict[str, Any]:
    with get_conn() as conn:
        deliveries = gw.dispatch_webhook_event(
            conn,
            "gateway.ping",
            {"message": "Test signed webhook from TriagePay Hub", "timestamp": utc_now_iso()},
        )
        return {"fired": len(deliveries), "deliveries": deliveries}


@router.post("/api/gateway/webhooks/verify")
def api_verify_webhook(req: WebhookVerifyRequest) -> dict[str, Any]:
    return verify_webhook_signature(
        secret=req.secret,
        raw_body=req.raw_body,
        signature_header=req.signature_header,
        tolerance_seconds=req.tolerance_seconds,
    )


@router.post("/api/gateway/webhook-receiver")
async def local_webhook_receiver(request: Request) -> dict[str, Any]:
    raw_bytes = await request.body()
    raw_body = raw_bytes.decode("utf-8", errors="replace")
    sig_header = request.headers.get("X-PayHub-Signature", "")
    ev_type = request.headers.get("X-PayHub-Event", "unknown")
    try:
        parsed = json.loads(raw_body)
        ev_id = str(parsed.get("id") or new_id("evt"))
    except json.JSONDecodeError:
        ev_id = new_id("evt")

    with get_conn() as conn:
        ep = conn.execute("SELECT secret FROM webhook_endpoints WHERE id = 'we_local_inbox'").fetchone()
        verified: int | None = None
        reason = "No local secret configured"
        if ep and sig_header:
            v = verify_webhook_signature(ep["secret"], raw_bytes, sig_header)
            verified = 1 if v["valid"] else 0
            reason = v["reason"]
        conn.execute(
            """
            INSERT INTO local_webhook_inbox
            (id, event_id, event_type, signature_header, raw_body, verified, verification_reason, received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (new_id("inb"), ev_id, ev_type, sig_header, raw_body, verified, reason, utc_now_iso()),
        )
        return {"received": True, "signature_verified": bool(verified)}
