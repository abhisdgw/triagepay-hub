from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app
from app.security import sign_webhook_payload, verify_webhook_signature


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_gateway.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setenv("LLM_API_KEY", "")
    init_db(seed=True)
    with TestClient(app) as tc:
        yield tc


def test_idempotency_replay_and_conflict(client: TestClient):
    payload = {
        "amount_minor": 4999,
        "currency": "USD",
        "customer_email": "idem@example.com",
        "description": "Idempotency check",
    }
    r1 = client.post("/api/gateway/payment-intents", json=payload, headers={"Idempotency-Key": "k-001"})
    assert r1.status_code == 201
    pi_id = r1.json()["id"]

    # Exact replay returns same object + replay header
    r2 = client.post("/api/gateway/payment-intents", json=payload, headers={"Idempotency-Key": "k-001"})
    assert r2.status_code == 201
    assert r2.headers.get("X-Idempotency-Replayed") == "true"
    assert r2.json()["id"] == pi_id

    # Different payload with same key -> 409 Conflict
    bad_payload = {**payload, "amount_minor": 9999}
    r3 = client.post("/api/gateway/payment-intents", json=bad_payload, headers={"Idempotency-Key": "k-001"})
    assert r3.status_code == 409


def test_card_checkout_refund_and_over_refund_guard(client: TestClient):
    r = client.post(
        "/api/gateway/payment-intents",
        json={"amount_minor": 10000, "currency": "USD", "customer_email": "card@example.com", "description": "Test Order"},
    )
    assert r.status_code == 201
    pi = r.json()
    sess = pi["checkout_session_id"]

    # Insufficient funds fails cleanly
    fail = client.post(
        f"/api/gateway/checkout/{sess}/pay",
        json={"method_type": "card", "card_number": "4000000000009995", "exp_month": 12, "exp_year": 2029, "cvc": "424"},
    )
    assert fail.status_code == 200
    assert fail.json()["result"] == "failed"
    assert fail.json()["failure_code"] == "insufficient_funds"

    # Retry with valid card succeeds
    ok = client.post(
        f"/api/gateway/checkout/{sess}/pay",
        json={"method_type": "card", "card_number": "4242424242424242", "exp_month": 12, "exp_year": 2029, "cvc": "424"},
    )
    assert ok.status_code == 200
    assert ok.json()["result"] == "succeeded"

    # Partial refund ($40)
    rf1 = client.post(f"/api/gateway/payment-intents/{pi['id']}/refund", json={"amount_minor": 4000, "reason": "partial"})
    assert rf1.status_code == 200
    assert rf1.json()["amount_minor"] == 4000

    # Over-refund ($70 when only $60 remains) is strictly rejected
    rf_bad = client.post(f"/api/gateway/payment-intents/{pi['id']}/refund", json={"amount_minor": 7000, "reason": "too_much"})
    assert rf_bad.status_code == 400
    assert rf_bad.json()["detail"]["code"] == "over_refund"

    # Remaining refund ($60) completes full refund
    rf2 = client.post(f"/api/gateway/payment-intents/{pi['id']}/refund", json={"amount_minor": 6000, "reason": "rest"})
    assert rf2.status_code == 200

    detail = client.get(f"/api/gateway/payment-intents/{pi['id']}").json()
    assert detail["status"] == "refunded"
    assert detail["amount_refundable_minor"] == 0

    # Double-entry ledger remains balanced
    ledger = client.get("/api/gateway/ledger").json()
    assert ledger["balanced"] is True


def test_3ds_otp_and_manual_capture_and_void(client: TestClient):
    # 3DS with manual capture -> partial capture
    pi1 = client.post(
        "/api/gateway/payment-intents",
        json={"amount_minor": 20000, "currency": "USD", "capture_method": "manual", "customer_email": "m@example.com"},
    ).json()
    step1 = client.post(
        f"/api/gateway/checkout/{pi1['checkout_session_id']}/pay",
        json={"method_type": "card", "card_number": "4000002500003155", "exp_month": 12, "exp_year": 2029, "cvc": "424"},
    ).json()
    assert step1["result"] == "requires_3ds"

    step2 = client.post(
        f"/api/gateway/checkout/{pi1['checkout_session_id']}/pay",
        json={"method_type": "card", "card_number": "4000002500003155", "exp_month": 12, "exp_year": 2029, "cvc": "424", "otp": "123456"},
    ).json()
    assert step2["result"] == "authorized"
    assert step2["payment_intent"]["status"] == "requires_capture"

    cap = client.post(f"/api/gateway/payment-intents/{pi1['id']}/capture", json={"amount_minor": 12000})
    assert cap.status_code == 200
    assert cap.json()["status"] == "succeeded"
    assert cap.json()["amount_captured_minor"] == 12000

    # High-risk manual auth -> void
    pi2 = client.post(
        "/api/gateway/payment-intents",
        json={"amount_minor": 50000, "currency": "USD", "capture_method": "manual"},
    ).json()
    auth = client.post(
        f"/api/gateway/checkout/{pi2['checkout_session_id']}/pay",
        json={"method_type": "card", "card_number": "4000000100000019", "exp_month": 12, "exp_year": 2029, "cvc": "424"},
    ).json()
    assert auth["result"] == "authorized"
    assert auth["payment_intent"]["risk_score"] == 91

    voided = client.post(f"/api/gateway/payment-intents/{pi2['id']}/void")
    assert voided.status_code == 200
    assert voided.json()["status"] == "canceled"

    # Ledger balanced after partial capture release + void reversal
    assert client.get("/api/gateway/ledger").json()["balanced"] is True


def test_upi_checkout_and_signed_webhooks(client: TestClient):
    pi = client.post(
        "/api/gateway/payment-intents",
        json={"amount_minor": 499900, "currency": "INR", "customer_email": "upi@example.com"},
    ).json()
    res = client.post(
        f"/api/gateway/checkout/{pi['checkout_session_id']}/pay",
        json={"method_type": "upi", "upi_vpa": "success@upi"},
    ).json()
    assert res["result"] == "succeeded"

    wh = client.get("/api/gateway/webhooks").json()
    assert len(wh["local_inbox"]) >= 2
    assert all(m["verified"] is True for m in wh["local_inbox"])

    # Direct HMAC verifier checks
    secret = "whsec_unit_test_secret"
    body = '{"event":"payment.succeeded","amount":499900}'
    sig, ts = sign_webhook_payload(secret, body, timestamp=int(time.time()))
    assert verify_webhook_signature(secret, body, sig)["valid"] is True
    assert verify_webhook_signature(secret, body + "!", sig)["valid"] is False
    stale_sig, _ = sign_webhook_payload(secret, body, timestamp=ts - 1000)
    assert verify_webhook_signature(secret, body, stale_sig, tolerance_seconds=300)["valid"] is False
