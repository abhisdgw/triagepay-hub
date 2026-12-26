from __future__ import annotations

from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_storefront.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setenv("LLM_API_KEY", "")
    init_db(seed=True)
    with TestClient(app) as tc:
        yield tc


def test_website_and_dashboard_routes(client: TestClient):
    home = client.get("/")
    assert home.status_code == 200
    assert "Automate Triage." in home.text

    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert "TriagePay Hub" in dash.text

    redir = client.get("/app", follow_redirects=False)
    assert redir.status_code == 302
    assert redir.headers["location"] == "/dashboard"


def test_storefront_catalog_checkout_and_receipt(client: TestClient):
    cat = client.get("/api/storefront/catalog?currency=INR").json()
    assert cat["currency"] == "INR"
    assert len(cat["plans"]) == 3
    assert len(cat["addons"]) == 3

    # Server computes total; Idempotency-Key replays cleanly
    body = {
        "items": [{"sku": "plan_growth", "quantity": 1}, {"sku": "addon_credits_10k", "quantity": 2}],
        "currency": "USD",
        "customer_email": "buyer@acme.example",
        "customer_name": "Acme Buyer",
        "capture_method": "automatic",
    }
    r1 = client.post("/api/storefront/checkout", json=body, headers={"Idempotency-Key": "sf-001"})
    assert r1.status_code == 201
    data = r1.json()
    assert data["amount_minor"] == 9900 + 4900 * 2
    assert data["checkout_url"].startswith("/checkout/cs_")

    r2 = client.post("/api/storefront/checkout", json=body, headers={"Idempotency-Key": "sf-001"})
    assert r2.status_code == 201
    assert r2.headers.get("X-Idempotency-Replayed") == "true"
    assert r2.json()["payment_intent_id"] == data["payment_intent_id"]

    # Complete hosted checkout and verify public receipt
    pay = client.post(
        f"/api/gateway/checkout/{data['checkout_session_id']}/pay",
        json={"method_type": "card", "card_number": "4242424242424242", "exp_month": 12, "exp_year": 2029, "cvc": "424"},
    )
    assert pay.status_code == 200
    assert pay.json()["result"] == "succeeded"

    receipt = client.get(f"/api/storefront/orders/{data['payment_intent_id']}").json()
    assert receipt["status"] == "succeeded"
    assert receipt["amount_minor"] == 19700
    assert "risk_score" not in receipt  # No internal risk leak on public receipt


def test_storefront_support_intake_and_tracking(client: TestClient):
    res = client.post(
        "/api/storefront/support",
        json={
            "domain_id": "billing",
            "name": "Aria",
            "email": "aria@acme.example",
            "payment_intent_id": "pi_dup1001b",
            "subject": "Duplicate charge inquiry",
            "message": "Card 4532 0151 1283 0366 was charged twice.",
        },
    )
    assert res.status_code == 200
    ticket = res.json()
    assert ticket["ticket_id"].startswith("tr_")
    assert ticket["redaction_count"] >= 1
    assert ticket["needs_llm_key"] is True

    track = client.get(f"/api/storefront/support/{ticket['ticket_id']}").json()
    assert track["ticket_id"] == ticket["ticket_id"]
    assert track["redaction_count"] >= 1
