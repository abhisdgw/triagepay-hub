from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.db import get_conn, init_db
from app.llm import LLMResult, set_test_llm_hook
from app.main import app


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_pipeline.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setenv("LLM_API_KEY", "")
    set_test_llm_hook(None)
    init_db(seed=True)
    with TestClient(app) as tc:
        yield tc
    set_test_llm_hook(None)


def _make_fake_llm(decision_override: dict[str, Any] | None = None):
    def _hook(stage: str, _system_prompt: str, _ctx: dict[str, Any]) -> LLMResult:
        if stage == "plan":
            return LLMResult(
                data={
                    "summary": "Customer reports duplicate $149 charge and threatens chargeback.",
                    "suspected_category": "duplicate_charge",
                    "steps": [
                        {"step": "Verify payment intents", "rationale": "Confirm duplicate capture", "context_tool": "customer_payments"},
                        {"step": "Check refund policy KB", "rationale": "Follow policy thresholds", "context_tool": "domain_kb"},
                    ],
                    "context_lookups": [
                        {"tool": "customer_payments", "target": "cus_aria", "reason": "Inspect duplicate charges"},
                        {"tool": "transaction_detail", "target": "pi_dup1001b", "reason": "Check refundable balance"},
                        {"tool": "domain_kb", "target": "duplicate refund", "reason": "Retrieve SOP"},
                    ],
                    "risk_hypotheses": ["Chargeback fee risk if unaddressed"],
                },
                provider="test_mock",
                model="mock-v1",
                prompt_tokens=120,
                completion_tokens=60,
                latency_ms=12,
                raw_text="{}",
            )
        base_dec = {
            "category": "duplicate_charge",
            "priority": "P3",  # Rule should escalate this to P1 due to 'chargeback'!
            "severity": "high",
            "confidence": 0.95,
            "risk_score": 40,
            "recommended_action": {
                "type": "refund_payment",
                "parameters": {
                    "payment_intent_id": "pi_dup1001b",
                    "amount_minor": 14900,
                    "reason": "Verified duplicate charge refund",
                },
            },
            "rationale": "Verified two identical $149 captures for Aria.",
            "policy_citations": ["Standard Refund & Duplicate Charge Policy"],
            "customer_reply_draft": "We confirmed the duplicate charge and are issuing a full refund.",
            "alternatives": ["Offer account credit"],
        }
        if decision_override:
            base_dec.update(decision_override)
        return LLMResult(
            data=base_dec,
            provider="test_mock",
            model="mock-v1",
            prompt_tokens=200,
            completion_tokens=90,
            latency_ms=18,
            raw_text="{}",
        )

    return _hook


def test_clean_and_missing_llm_key_fails_honestly(client: TestClient):
    res = client.post(
        "/api/triage/items",
        json={
            "domain_id": "billing",
            "source": "email",
            "sender_email": "aria.sharma@acme.example",
            "subject": "Double charged",
            "body": "<b>Card:</b> 4532 0151 1283 0366 CVV: 842 key sk-proj-1234567890abcdef",
        },
    )
    assert res.status_code == 200
    item = res.json()
    assert item["status"] == "llm_not_configured"
    assert item["current_stage"] == "plan"
    clean = item["clean_output"]
    assert "4532 0151 1283 0366" not in clean["clean_body"]
    assert "[REDACTED_CARD:****0366]" in clean["clean_body"]
    assert "[REDACTED_CVV]" in clean["clean_body"]
    assert "[REDACTED_SECRET]" in clean["clean_body"]
    assert "<b>" not in clean["clean_body"]


def test_full_8_stage_pipeline_with_approval_and_gateway_refund(client: TestClient):
    set_test_llm_hook(_make_fake_llm())
    res = client.post(
        "/api/triage/items",
        json={
            "domain_id": "billing",
            "source": "email",
            "sender_email": "aria.sharma@acme.example",
            "customer_id": "cus_aria",
            "transaction_id": "pi_dup1001b",
            "subject": "Charged twice ($149.00) - chargeback risk",
            "body": "Please refund pi_dup1001b or I will file a bank dispute chargeback. Card 4532015112830366.",
        },
    )
    assert res.status_code == 200
    item = res.json()
    # Paused at Stage 6 Human Approval
    assert item["status"] == "awaiting_approval"
    assert item["current_stage"] == "approval"
    # Deterministic chargeback rule upgraded P3 -> P1
    assert item["priority"] == "P1"
    assert item["context_output"]["metrics"]["transactions_found"] >= 2
    assert "[REDACTED_CARD:****0366]" in item["clean_output"]["clean_body"]

    # Human approves -> executes real refund in gateway -> logs completion
    apr = client.post(
        f"/api/triage/items/{item['id']}/approve",
        json={"decision": "approve", "reviewer": "abhishek", "note": "Confirmed duplicate"},
    )
    assert apr.status_code == 200
    done = apr.json()
    assert done["status"] == "completed"
    assert done["current_stage"] == "log"
    assert done["act_output"]["status"] == "succeeded"

    pi_after = client.get("/api/gateway/payment-intents/pi_dup1001b").json()
    assert pi_after["status"] == "refunded"
    assert pi_after["amount_refunded_minor"] == 14900

    assert client.get("/api/gateway/ledger").json()["balanced"] is True
    assert client.get("/api/audit/verify").json()["valid"] is True


def test_modify_approve_and_reject_and_auto_approve(client: TestClient):
    set_test_llm_hook(_make_fake_llm())
    # 1. Modify & approve to partial refund ($50 instead of $149)
    item = client.post(
        "/api/triage/items",
        json={"domain_id": "billing", "subject": "Refund request", "body": "Refund pi_ok2002?", "customer_id": "cus_aria", "transaction_id": "pi_dup1001a"},
    ).json()
    mod = client.post(
        f"/api/triage/items/{item['id']}/approve",
        json={
            "decision": "modify_approve",
            "reviewer": "lead",
            "note": "Issue partial courtesy refund",
            "modified_action": {
                "type": "refund_payment",
                "parameters": {"payment_intent_id": "pi_dup1001a", "amount_minor": 5000, "reason": "partial courtesy"},
            },
        },
    ).json()
    assert mod["status"] == "completed"
    assert mod["approval_output"]["status"] == "modified_and_approved"
    assert client.get("/api/gateway/payment-intents/pi_dup1001a").json()["amount_refunded_minor"] == 5000

    # 2. Reject skips Act
    item2 = client.post(
        "/api/triage/items",
        json={"domain_id": "billing", "subject": "Dispute", "body": "Want refund", "customer_id": "cus_marcus"},
    ).json()
    rej = client.post(
        f"/api/triage/items/{item2['id']}/approve",
        json={"decision": "reject", "reviewer": "lead", "note": "Outside policy"},
    ).json()
    assert rej["status"] == "rejected"
    assert rej["act_output"]["status"] == "skipped"

    # 3. Auto-approve low-risk draft_reply in support domain
    set_test_llm_hook(
        _make_fake_llm(
            decision_override={
                "category": "general_inquiry",
                "priority": "P4",
                "severity": "low",
                "confidence": 0.96,
                "risk_score": 5,
                "recommended_action": {"type": "draft_reply", "parameters": {"subject": "Re: Hours", "body": "We are open 24/7."}},
            }
        )
    )
    auto_item = client.post(
        "/api/triage/items",
        json={"domain_id": "support", "subject": "Support hours", "body": "What are your support hours?"},
    ).json()
    assert auto_item["status"] == "completed"
    assert auto_item["approval_output"]["status"] == "auto_approved"


def test_custom_domain_settings_masking_and_tamper_detection(client: TestClient):
    # API key is masked when read back
    upd = client.put("/api/settings", json={"llm_provider": "openai", "llm_api_key": "sk-super-secret-value-1234"}).json()
    assert upd["has_api_key"] is True
    assert "super-secret" not in upd["api_key_masked"]
    assert upd["api_key_masked"].startswith("sk-s")

    # Custom domain CRUD
    dom = client.post(
        "/api/domains",
        json={
            "id": "logistics",
            "name": "Logistics & Shipping",
            "categories": ["delayed_parcel", "damaged_box"],
            "allowed_actions": ["draft_reply", "assign_queue", "refund_payment"],
        },
    )
    assert dom.status_code == 200
    assert dom.json()["id"] == "logistics"

    # Tamper detection on audit hash chain
    assert client.get("/api/audit/verify").json()["valid"] is True
    with get_conn() as conn:
        conn.execute("UPDATE audit_logs SET actor = 'tampered_actor' WHERE seq = 1")
    ver = client.get("/api/audit/verify").json()
    assert ver["valid"] is False
    assert ver["broken_at_seq"] == 1
