from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from app.db import append_audit_log, get_runtime_settings, post_journal
from app.models import (
    CheckoutPayRequest,
    PaymentIntentCreateRequest,
    RefundRequest,
    WebhookEndpointCreateRequest,
)
from app.security import (
    canonical_json,
    luhn_valid,
    new_id,
    sha256_hex,
    sign_webhook_payload,
    utc_now_iso,
    verify_webhook_signature,
)


class GatewayError(Exception):
    def __init__(self, message: str, status_code: int = 400, code: str = "gateway_error") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


CURRENCY_SYMBOLS = {
    "USD": "$",
    "INR": "₹",
    "EUR": "€",
    "GBP": "£",
}


def format_minor(amount_minor: int, currency: str) -> str:
    cur = (currency or "USD").upper()
    sym = CURRENCY_SYMBOLS.get(cur, f"{cur} ")
    return f"{sym}{amount_minor / 100:,.2f}"


def _calc_fee(conn: sqlite3.Connection, amount_minor: int) -> int:
    settings = get_runtime_settings(conn)
    fee_bps = int(settings.get("gateway_platform_fee_bps") or 250)
    fixed_fee = int(settings.get("gateway_fixed_fee_minor") or 30)
    if amount_minor <= 0:
        return 0
    raw = (amount_minor * fee_bps) // 10000 + fixed_fee
    return min(raw, amount_minor)


def serialize_payment_intent(row: sqlite3.Row, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    base_url = "http://127.0.0.1:8000"
    if conn is not None:
        base_url = get_runtime_settings(conn).get("gateway_public_base_url", base_url).rstrip("/")
    data = dict(row)
    data["metadata"] = json.loads(data.pop("metadata_json", "{}") or "{}")
    data["requires_3ds"] = bool(data.get("requires_3ds"))
    data["amount_display"] = format_minor(int(data["amount_minor"]), data["currency"])
    data["amount_refundable_minor"] = max(
        0, int(data["amount_captured_minor"]) - int(data["amount_refunded_minor"])
    )
    data["checkout_url"] = f"/checkout/{data['checkout_session_id']}"
    data["checkout_absolute_url"] = f"{base_url}/checkout/{data['checkout_session_id']}"
    return data


def _record_event(conn: sqlite3.Connection, pi_id: str, event_type: str, detail: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO payment_events (id, payment_intent_id, event_type, detail_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (new_id("evt"), pi_id, event_type, json.dumps(detail, ensure_ascii=False, default=str), utc_now_iso()),
    )


# ---------- Idempotency ----------

def check_idempotency(
    conn: sqlite3.Connection,
    idempotency_key: str | None,
    method: str,
    path: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]] | None:
    if not idempotency_key:
        return None
    key = idempotency_key.strip()
    if not key:
        return None
    req_hash = sha256_hex(f"{method.upper()}:{path}:{canonical_json(payload)}")
    row = conn.execute(
        "SELECT request_hash, status_code, response_json FROM idempotency_keys WHERE idempotency_key = ?",
        (key,),
    ).fetchone()
    if not row:
        return None
    if row["request_hash"] != req_hash:
        raise GatewayError(
            "Idempotency-Key was already used with a different request payload.",
            status_code=409,
            code="idempotency_conflict",
        )
    return int(row["status_code"]), json.loads(row["response_json"])


def save_idempotency(
    conn: sqlite3.Connection,
    idempotency_key: str | None,
    method: str,
    path: str,
    payload: dict[str, Any],
    status_code: int,
    response_body: dict[str, Any],
) -> None:
    if not idempotency_key or not idempotency_key.strip():
        return
    req_hash = sha256_hex(f"{method.upper()}:{path}:{canonical_json(payload)}")
    conn.execute(
        """
        INSERT OR REPLACE INTO idempotency_keys
        (idempotency_key, method, path, request_hash, status_code, response_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            idempotency_key.strip(),
            method.upper(),
            path,
            req_hash,
            status_code,
            json.dumps(response_body, ensure_ascii=False, default=str),
            utc_now_iso(),
        ),
    )


# ---------- Customers ----------

def ensure_customer(
    conn: sqlite3.Connection,
    customer_id: str = "",
    email: str = "",
    name: str = "",
) -> tuple[str | None, str]:
    if customer_id:
        row = conn.execute("SELECT id, email FROM customers WHERE id = ?", (customer_id,)).fetchone()
        if row:
            return row["id"], email or row["email"]
    if email:
        clean_email = email.strip().lower()
        row = conn.execute("SELECT id, email FROM customers WHERE lower(email) = ?", (clean_email,)).fetchone()
        if row:
            return row["id"], row["email"]
        cid = customer_id or new_id("cus")
        conn.execute(
            "INSERT INTO customers (id, email, name, risk_tier, notes, created_at) VALUES (?, ?, ?, 'standard', '', ?)",
            (cid, clean_email, name or clean_email.split("@")[0], utc_now_iso()),
        )
        return cid, clean_email
    return None, ""


# ---------- Webhooks ----------

def create_webhook_endpoint(conn: sqlite3.Connection, req: WebhookEndpointCreateRequest) -> dict[str, Any]:
    eid = new_id("we")
    secret = req.secret.strip() or f"whsec_{secrets.token_hex(16)}"
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO webhook_endpoints (id, url, secret, events_json, description, enabled, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (eid, req.url.strip(), secret, json.dumps(req.events or ["*"]), req.description, 1 if req.enabled else 0, now),
    )
    row = conn.execute("SELECT * FROM webhook_endpoints WHERE id = ?", (eid,)).fetchone()
    return _serialize_endpoint(row)


def _serialize_endpoint(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["events"] = json.loads(d.pop("events_json", '["*"]'))
    d["enabled"] = bool(d["enabled"])
    return d


def dispatch_webhook_event(conn: sqlite3.Connection, event_type: str, data_object: dict[str, Any]) -> list[dict[str, Any]]:
    event_id = new_id("evt")
    envelope = {
        "id": event_id,
        "type": event_type,
        "created_at": utc_now_iso(),
        "data": {"object": data_object},
    }
    raw_body = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False, default=str)
    endpoints = conn.execute("SELECT * FROM webhook_endpoints WHERE enabled = 1").fetchall()
    timeout = float(get_runtime_settings(conn).get("webhook_timeout_seconds") or 8)
    deliveries: list[dict[str, Any]] = []

    for ep in endpoints:
        subscribed = json.loads(ep["events_json"] or '["*"]')
        if "*" not in subscribed and event_type not in subscribed:
            continue
        deliveries.append(_deliver_to_endpoint(conn, ep, event_id, event_type, raw_body, timeout, attempts=1))
    return deliveries


def _is_local_receiver(url: str) -> bool:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    return path == "/api/gateway/webhook-receiver"


def _deliver_to_endpoint(
    conn: sqlite3.Connection,
    ep: sqlite3.Row,
    event_id: str,
    event_type: str,
    raw_body: str,
    timeout: float,
    attempts: int,
    delivery_id: str | None = None,
) -> dict[str, Any]:
    sig_header, _ = sign_webhook_payload(ep["secret"], raw_body)
    did = delivery_id or new_id("whd")
    start = time.perf_counter()
    status = "failed"
    status_code: int | None = None
    response_body = ""

    if _is_local_receiver(ep["url"]):
        # Record directly into the built-in local inbox to avoid self-HTTP deadlock in single-worker dev mode
        verification = verify_webhook_signature(ep["secret"], raw_body, sig_header)
        conn.execute(
            """
            INSERT INTO local_webhook_inbox
            (id, event_id, event_type, signature_header, raw_body, verified, verification_reason, received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("inb"),
                event_id,
                event_type,
                sig_header,
                raw_body,
                1 if verification["valid"] else 0,
                verification["reason"],
                utc_now_iso(),
            ),
        )
        status = "succeeded"
        status_code = 200
        response_body = json.dumps({"received": True, "signature_verified": verification["valid"]})
    else:
        headers = {
            "Content-Type": "application/json",
            "X-PayHub-Signature": sig_header,
            "X-PayHub-Event": event_type,
            "X-PayHub-Delivery": did,
        }
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(ep["url"], content=raw_body.encode("utf-8"), headers=headers)
            status_code = resp.status_code
            response_body = resp.text[:1000]
            status = "succeeded" if 200 <= resp.status_code < 300 else "failed"
        except httpx.HTTPError as exc:
            status = "failed"
            response_body = str(exc)[:1000]

    latency_ms = int((time.perf_counter() - start) * 1000)
    now = utc_now_iso()
    if delivery_id:
        conn.execute(
            """
            UPDATE webhook_deliveries
            SET signature_header = ?, status = ?, status_code = ?, response_body = ?,
                attempts = ?, latency_ms = ?, delivered_at = ?
            WHERE id = ?
            """,
            (sig_header, status, status_code, response_body, attempts, latency_ms, now, did),
        )
    else:
        conn.execute(
            """
            INSERT INTO webhook_deliveries
            (id, endpoint_id, event_id, event_type, payload_json, signature_header, status, status_code,
             response_body, attempts, latency_ms, created_at, delivered_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                did,
                ep["id"],
                event_id,
                event_type,
                raw_body,
                sig_header,
                status,
                status_code,
                response_body,
                attempts,
                latency_ms,
                now,
                now,
            ),
        )
    return {
        "id": did,
        "endpoint_id": ep["id"],
        "event_id": event_id,
        "event_type": event_type,
        "status": status,
        "status_code": status_code,
        "latency_ms": latency_ms,
    }


def retry_webhook_delivery(conn: sqlite3.Connection, delivery_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM webhook_deliveries WHERE id = ?", (delivery_id,)).fetchone()
    if not row:
        raise GatewayError("Webhook delivery not found", status_code=404, code="not_found")
    ep = conn.execute("SELECT * FROM webhook_endpoints WHERE id = ?", (row["endpoint_id"],)).fetchone()
    if not ep:
        raise GatewayError("Webhook endpoint no longer exists", status_code=404, code="not_found")
    timeout = float(get_runtime_settings(conn).get("webhook_timeout_seconds") or 8)
    return _deliver_to_endpoint(
        conn,
        ep,
        row["event_id"],
        row["event_type"],
        row["payload_json"],
        timeout,
        attempts=int(row["attempts"]) + 1,
        delivery_id=delivery_id,
    )


# ---------- Payment Intent Lifecycle ----------

def create_payment_intent(
    conn: sqlite3.Connection,
    req: PaymentIntentCreateRequest,
    *,
    actor: str = "api",
) -> dict[str, Any]:
    pi_id = new_id("pi")
    sess_id = new_id("cs")
    now = utc_now_iso()
    currency = req.currency.upper()
    customer_id, customer_email = ensure_customer(
        conn,
        customer_id=req.customer_id,
        email=req.customer_email,
        name=req.customer_name,
    )
    conn.execute(
        """
        INSERT INTO payment_intents
        (id, checkout_session_id, customer_id, customer_email, amount_minor, currency, description,
         capture_method, status, amount_authorized_minor, amount_captured_minor, amount_refunded_minor,
         platform_fee_minor, risk_score, metadata_json, return_url, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'requires_payment_method', 0, 0, 0, 0, 0, ?, ?, ?, ?)
        """,
        (
            pi_id,
            sess_id,
            customer_id,
            customer_email,
            req.amount_minor,
            currency,
            req.description.strip() or "Sandbox Payment",
            req.capture_method,
            json.dumps(req.metadata or {}, ensure_ascii=False),
            req.return_url.strip(),
            now,
            now,
        ),
    )
    _record_event(conn, pi_id, "payment_intent.created", {"amount_minor": req.amount_minor, "currency": currency})
    row = conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone()
    serialized = serialize_payment_intent(row, conn)
    append_audit_log(
        conn,
        stage="gateway",
        event_type="payment_intent.created",
        actor=actor,
        payload={"payment_intent_id": pi_id, "amount_minor": req.amount_minor, "currency": currency},
    )
    dispatch_webhook_event(conn, "payment_intent.created", serialized)
    return serialized


def _evaluate_test_payment_method(req: CheckoutPayRequest) -> dict[str, Any]:
    if req.method_type == "card":
        digits = re.sub(r"\D", "", req.card_number or "")
        if not digits:
            raise GatewayError("Card number is required", status_code=400, code="missing_card")
        if not luhn_valid(digits):
            raise GatewayError("Invalid card number (failed Luhn check)", status_code=400, code="invalid_card_number")
        if req.exp_month is not None and not (1 <= req.exp_month <= 12):
            raise GatewayError("Invalid expiry month (1-12)", status_code=400, code="invalid_expiry")
        brand = "Visa" if digits.startswith("4") else "Mastercard" if digits.startswith("5") else "Amex" if digits.startswith("3") else "Card"
        last4 = digits[-4:]
        summary = f"{brand} •••• {last4}"
        if last4 == "0002":
            return {"outcome": "decline", "code": "card_declined", "message": "Your card was declined by the issuer.", "summary": summary, "risk": 45}
        if last4 == "9995":
            return {"outcome": "decline", "code": "insufficient_funds", "message": "Your card has insufficient funds.", "summary": summary, "risk": 22}
        if last4 == "0069":
            return {"outcome": "decline", "code": "expired_card", "message": "Your card has expired.", "summary": summary, "risk": 30}
        if last4 == "3155" and req.otp != "123456":
            return {"outcome": "requires_3ds", "summary": summary, "risk": 28}
        if last4 == "0019":
            return {"outcome": "high_risk", "summary": summary, "risk": 91}
        return {"outcome": "success", "summary": summary, "risk": 10}

    if req.method_type == "upi":
        vpa = (req.upi_vpa or "").strip().lower()
        if not vpa or "@" not in vpa:
            raise GatewayError("Enter a valid UPI ID (e.g. success@upi)", status_code=400, code="invalid_vpa")
        if vpa.startswith("decline"):
            return {"outcome": "decline", "code": "upi_declined", "message": "UPI collect request was declined.", "summary": f"UPI {vpa}", "risk": 25}
        if vpa.startswith("insufficient"):
            return {"outcome": "decline", "code": "insufficient_funds", "message": "Bank account has insufficient balance.", "summary": f"UPI {vpa}", "risk": 20}
        if vpa.startswith("otp") and req.otp != "123456":
            return {"outcome": "requires_3ds", "summary": f"UPI {vpa}", "risk": 24}
        return {"outcome": "success", "summary": f"UPI {vpa}", "risk": 8}

    if req.method_type == "netbanking":
        bank = (req.bank_code or "HDFC").strip().upper()
        if "FAIL" in bank:
            return {"outcome": "decline", "code": "bank_declined", "message": "Bank authorization failed.", "summary": f"NetBanking {bank}", "risk": 30}
        return {"outcome": "success", "summary": f"NetBanking {bank}", "risk": 12}

    wallet = (req.wallet_provider or "PayHub Wallet").strip()
    if "FAIL" in wallet.upper():
        return {"outcome": "decline", "code": "wallet_declined", "message": "Wallet balance insufficient.", "summary": f"Wallet {wallet}", "risk": 20}
    return {"outcome": "success", "summary": f"Wallet {wallet}", "risk": 10}


def process_checkout_payment(
    conn: sqlite3.Connection,
    session_id: str,
    req: CheckoutPayRequest,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM payment_intents WHERE checkout_session_id = ?", (session_id,)).fetchone()
    if not row:
        raise GatewayError("Checkout session not found", status_code=404, code="not_found")
    if row["status"] in ("succeeded", "partially_refunded", "refunded", "canceled", "requires_capture"):
        raise GatewayError(f"Payment intent cannot be paid in status '{row['status']}'", status_code=409, code="invalid_state")

    evaluation = _evaluate_test_payment_method(req)
    now = utc_now_iso()
    pi_id = row["id"]
    amount = int(row["amount_minor"])
    currency = row["currency"]
    risk = int(evaluation["risk"])
    summary = evaluation["summary"]

    if evaluation["outcome"] == "requires_3ds":
        conn.execute(
            """
            UPDATE payment_intents
            SET status = 'requires_action', requires_3ds = 1, payment_method_type = ?,
                payment_method_summary = ?, risk_score = ?, updated_at = ?
            WHERE id = ?
            """,
            (req.method_type, summary, risk, now, pi_id),
        )
        _record_event(conn, pi_id, "payment.requires_3ds", {"summary": summary})
        updated = serialize_payment_intent(conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone(), conn)
        return {"result": "requires_3ds", "hint": "Use sandbox OTP 123456 to complete authentication.", "payment_intent": updated}

    if evaluation["outcome"] == "decline" or (evaluation["outcome"] == "high_risk" and row["capture_method"] == "automatic"):
        code = evaluation.get("code", "fraud_suspected")
        msg = evaluation.get("message", "Blocked by sandbox risk rules (high risk score).")
        conn.execute(
            """
            UPDATE payment_intents
            SET status = 'failed', requires_3ds = 0, payment_method_type = ?, payment_method_summary = ?,
                risk_score = ?, failure_code = ?, failure_message = ?, updated_at = ?
            WHERE id = ?
            """,
            (req.method_type, summary, risk, code, msg, now, pi_id),
        )
        _record_event(conn, pi_id, "payment.failed", {"failure_code": code, "failure_message": msg, "risk_score": risk})
        updated = serialize_payment_intent(conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone(), conn)
        append_audit_log(
            conn,
            stage="gateway",
            event_type="payment.failed",
            actor="checkout",
            payload={"payment_intent_id": pi_id, "failure_code": code, "risk_score": risk},
        )
        dispatch_webhook_event(conn, "payment.failed", updated)
        return {"result": "failed", "failure_code": code, "failure_message": msg, "payment_intent": updated}

    # Manual capture authorization
    if row["capture_method"] == "manual":
        conn.execute(
            """
            UPDATE payment_intents
            SET status = 'requires_capture', requires_3ds = 0, amount_authorized_minor = ?,
                payment_method_type = ?, payment_method_summary = ?, risk_score = ?,
                failure_code = NULL, failure_message = NULL, updated_at = ?
            WHERE id = ?
            """,
            (amount, req.method_type, summary, risk, now, pi_id),
        )
        post_journal(
            conn,
            currency=currency,
            ref_type="payment_authorize",
            ref_id=pi_id,
            description=f"Authorization hold for {pi_id}",
            lines=[
                ("processor_clearing", "debit", amount),
                ("merchant_pending", "credit", amount),
            ],
        )
        _record_event(conn, pi_id, "payment.authorized", {"amount_minor": amount, "risk_score": risk})
        updated = serialize_payment_intent(conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone(), conn)
        append_audit_log(
            conn,
            stage="gateway",
            event_type="payment.authorized",
            actor="checkout",
            payload={"payment_intent_id": pi_id, "amount_minor": amount, "currency": currency, "risk_score": risk},
        )
        dispatch_webhook_event(conn, "payment.authorized", updated)
        return {"result": "authorized", "payment_intent": updated}

    # Automatic capture success
    fee = _calc_fee(conn, amount)
    conn.execute(
        """
        UPDATE payment_intents
        SET status = 'succeeded', requires_3ds = 0, amount_authorized_minor = ?, amount_captured_minor = ?,
            platform_fee_minor = ?, payment_method_type = ?, payment_method_summary = ?, risk_score = ?,
            failure_code = NULL, failure_message = NULL, updated_at = ?
        WHERE id = ?
        """,
        (amount, amount, fee, req.method_type, summary, risk, now, pi_id),
    )
    post_journal(
        conn,
        currency=currency,
        ref_type="payment_capture",
        ref_id=pi_id,
        description=f"Charge captured for {pi_id}",
        lines=[
            ("processor_clearing", "debit", amount),
            ("merchant_available", "credit", amount - fee),
            ("platform_fees", "credit", fee),
        ],
    )
    _record_event(conn, pi_id, "payment.succeeded", {"amount_minor": amount, "platform_fee_minor": fee})
    updated = serialize_payment_intent(conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone(), conn)
    append_audit_log(
        conn,
        stage="gateway",
        event_type="payment.succeeded",
        actor="checkout",
        payload={"payment_intent_id": pi_id, "amount_minor": amount, "fee_minor": fee, "currency": currency},
    )
    dispatch_webhook_event(conn, "payment.succeeded", updated)
    return {"result": "succeeded", "payment_intent": updated}


def capture_payment(
    conn: sqlite3.Connection,
    pi_id: str,
    amount_minor: int | None = None,
    *,
    actor: str = "api",
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone()
    if not row:
        raise GatewayError("Payment intent not found", status_code=404, code="not_found")
    if row["status"] != "requires_capture":
        raise GatewayError(f"Cannot capture payment in status '{row['status']}'", status_code=409, code="invalid_state")

    authorized = int(row["amount_authorized_minor"])
    capture_amt = authorized if amount_minor is None else int(amount_minor)
    if capture_amt <= 0 or capture_amt > authorized:
        raise GatewayError(
            f"Capture amount ({capture_amt}) must be between 1 and authorized amount ({authorized}).",
            status_code=400,
            code="invalid_amount",
        )
    fee = _calc_fee(conn, capture_amt)
    remainder = authorized - capture_amt
    lines = [
        ("merchant_pending", "debit", capture_amt),
        ("merchant_available", "credit", capture_amt - fee),
        ("platform_fees", "credit", fee),
    ]
    if remainder > 0:
        lines.extend([
            ("merchant_pending", "debit", remainder),
            ("processor_clearing", "credit", remainder),
        ])
    post_journal(
        conn,
        currency=row["currency"],
        ref_type="payment_capture",
        ref_id=pi_id,
        description=f"Manual capture for {pi_id}",
        lines=lines,
    )
    now = utc_now_iso()
    conn.execute(
        """
        UPDATE payment_intents
        SET status = 'succeeded', amount_captured_minor = ?, platform_fee_minor = ?, updated_at = ?
        WHERE id = ?
        """,
        (capture_amt, fee, now, pi_id),
    )
    _record_event(conn, pi_id, "payment.captured", {"amount_minor": capture_amt, "released_minor": remainder, "fee_minor": fee})
    updated = serialize_payment_intent(conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone(), conn)
    append_audit_log(
        conn,
        stage="gateway",
        event_type="payment.captured",
        actor=actor,
        payload={"payment_intent_id": pi_id, "amount_minor": capture_amt, "released_minor": remainder},
    )
    dispatch_webhook_event(conn, "payment.captured", updated)
    return updated


def void_payment(conn: sqlite3.Connection, pi_id: str, *, actor: str = "api", reason: str = "voided") -> dict[str, Any]:
    row = conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone()
    if not row:
        raise GatewayError("Payment intent not found", status_code=404, code="not_found")
    if row["status"] not in ("requires_payment_method", "requires_action", "requires_capture"):
        raise GatewayError(f"Cannot void/cancel payment in status '{row['status']}'", status_code=409, code="invalid_state")

    auth_amt = int(row["amount_authorized_minor"])
    if auth_amt > 0:
        post_journal(
            conn,
            currency=row["currency"],
            ref_type="payment_void",
            ref_id=pi_id,
            description=f"Void authorization hold for {pi_id}",
            lines=[
                ("merchant_pending", "debit", auth_amt),
                ("processor_clearing", "credit", auth_amt),
            ],
        )
    now = utc_now_iso()
    conn.execute(
        "UPDATE payment_intents SET status = 'canceled', failure_message = ?, updated_at = ? WHERE id = ?",
        (reason, now, pi_id),
    )
    _record_event(conn, pi_id, "payment.voided", {"reason": reason, "released_minor": auth_amt})
    updated = serialize_payment_intent(conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone(), conn)
    append_audit_log(
        conn,
        stage="gateway",
        event_type="payment.voided",
        actor=actor,
        payload={"payment_intent_id": pi_id, "reason": reason, "released_minor": auth_amt},
    )
    dispatch_webhook_event(conn, "payment.voided", updated)
    return updated


def create_refund(
    conn: sqlite3.Connection,
    pi_id: str,
    req: RefundRequest,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM payment_intents WHERE id = ?", (pi_id,)).fetchone()
    if not row:
        raise GatewayError("Payment intent not found", status_code=404, code="not_found")
    if row["status"] not in ("succeeded", "partially_refunded"):
        raise GatewayError(
            f"Cannot refund payment in status '{row['status']}'. Captured funds are required.",
            status_code=409,
            code="invalid_state",
        )
    captured = int(row["amount_captured_minor"])
    already_refunded = int(row["amount_refunded_minor"])
    refundable = captured - already_refunded
    refund_amt = refundable if req.amount_minor is None else int(req.amount_minor)

    if refund_amt <= 0:
        raise GatewayError("Refund amount must be positive.", status_code=400, code="invalid_amount")
    if refund_amt > refundable:
        raise GatewayError(
            f"Refund amount ({refund_amt}) exceeds remaining refundable balance ({refundable}).",
            status_code=400,
            code="over_refund",
        )

    rf_id = new_id("rf")
    now = utc_now_iso()
    new_refunded = already_refunded + refund_amt
    new_status = "refunded" if new_refunded >= captured else "partially_refunded"

    conn.execute(
        """
        INSERT INTO refunds (id, payment_intent_id, amount_minor, currency, reason, status, initiated_by, triage_item_id, created_at)
        VALUES (?, ?, ?, ?, ?, 'succeeded', ?, ?, ?)
        """,
        (rf_id, pi_id, refund_amt, row["currency"], req.reason, req.initiated_by, req.triage_item_id, now),
    )
    conn.execute(
        "UPDATE payment_intents SET amount_refunded_minor = ?, status = ?, updated_at = ? WHERE id = ?",
        (new_refunded, new_status, now, pi_id),
    )
    post_journal(
        conn,
        currency=row["currency"],
        ref_type="refund",
        ref_id=rf_id,
        description=f"Refund {rf_id} for {pi_id}: {req.reason}",
        lines=[
            ("merchant_available", "debit", refund_amt),
            ("customer_refunds", "credit", refund_amt),
        ],
    )
    _record_event(
        conn,
        pi_id,
        "refund.succeeded",
        {"refund_id": rf_id, "amount_minor": refund_amt, "reason": req.reason, "triage_item_id": req.triage_item_id},
    )
    refund_row = dict(conn.execute("SELECT * FROM refunds WHERE id = ?", (rf_id,)).fetchone())
    refund_row["amount_display"] = format_minor(refund_amt, row["currency"])
    append_audit_log(
        conn,
        stage="gateway",
        event_type="refund.succeeded",
        actor=req.initiated_by,
        item_id=req.triage_item_id,
        payload={
            "refund_id": rf_id,
            "payment_intent_id": pi_id,
            "amount_minor": refund_amt,
            "currency": row["currency"],
            "new_payment_status": new_status,
        },
    )
    dispatch_webhook_event(conn, "refund.succeeded", refund_row)
    return refund_row


# ---------- Ledger Summary ----------

def get_ledger_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT currency, account,
               SUM(CASE WHEN direction = 'debit' THEN amount_minor ELSE 0 END) AS debits,
               SUM(CASE WHEN direction = 'credit' THEN amount_minor ELSE 0 END) AS credits
        FROM ledger_entries
        GROUP BY currency, account
        ORDER BY currency, account
        """
    ).fetchall()

    totals_by_currency: dict[str, dict[str, int]] = {}
    accounts: list[dict[str, Any]] = []
    for r in rows:
        cur = r["currency"]
        deb = int(r["debits"] or 0)
        cred = int(r["credits"] or 0)
        accounts.append({
            "currency": cur,
            "account": r["account"],
            "debits_minor": deb,
            "credits_minor": cred,
            "net_credit_minus_debit_minor": cred - deb,
            "balance_display": format_minor(abs(cred - deb), cur),
        })
        bucket = totals_by_currency.setdefault(cur, {"debits": 0, "credits": 0})
        bucket["debits"] += deb
        bucket["credits"] += cred

    balanced = all(v["debits"] == v["credits"] for v in totals_by_currency.values())
    recent_entries = [
        {**dict(r), "amount_display": format_minor(int(r["amount_minor"]), r["currency"])}
        for r in conn.execute("SELECT * FROM ledger_entries ORDER BY seq DESC LIMIT 80").fetchall()
    ]
    return {
        "balanced": balanced,
        "totals_by_currency": totals_by_currency,
        "accounts": accounts,
        "recent_entries": recent_entries,
    }
