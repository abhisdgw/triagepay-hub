from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.config import get_db_path, get_env_defaults
from app.security import GENESIS_HASH, compute_audit_hash, new_id, utc_now_iso

_AUDIT_LOCK = threading.Lock()
_DB_INIT_LOCK = threading.Lock()

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS domains (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    categories_json TEXT NOT NULL,
    allowed_actions_json TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    system_instructions TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS domain_rules (
    id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    conditions_json TEXT NOT NULL,
    effect_json TEXT NOT NULL,
    priority_order INTEGER NOT NULL DEFAULT 100,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    FOREIGN KEY (domain_id) REFERENCES domains(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS kb_articles (
    id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL,
    title TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (domain_id) REFERENCES domains(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS triage_items (
    id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'api',
    subject TEXT NOT NULL DEFAULT '',
    sender_email TEXT NOT NULL DEFAULT '',
    customer_id TEXT NOT NULL DEFAULT '',
    transaction_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    current_stage TEXT NOT NULL,
    content_fingerprint TEXT NOT NULL DEFAULT '',
    raw_input_json TEXT NOT NULL,
    clean_output_json TEXT,
    plan_output_json TEXT,
    context_output_json TEXT,
    decide_output_json TEXT,
    approval_output_json TEXT,
    act_output_json TEXT,
    stage_timings_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT,
    priority TEXT,
    category TEXT,
    risk_score INTEGER,
    confidence REAL,
    llm_tokens_total INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_triage_status ON triage_items(status);
CREATE INDEX IF NOT EXISTS idx_triage_domain ON triage_items(domain_id);
CREATE INDEX IF NOT EXISTS idx_triage_fingerprint ON triage_items(content_fingerprint);

CREATE TABLE IF NOT EXISTS triage_approvals (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    proposed_action_json TEXT NOT NULL,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    final_action_json TEXT,
    reviewer TEXT,
    reviewer_note TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    FOREIGN KEY (item_id) REFERENCES triage_items(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_approvals_status ON triage_approvals(status);

CREATE TABLE IF NOT EXISTS audit_logs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL,
    item_id TEXT,
    stage TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_item ON audit_logs(item_id);

CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    risk_tier TEXT NOT NULL DEFAULT 'standard',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payment_intents (
    id TEXT PRIMARY KEY,
    checkout_session_id TEXT UNIQUE NOT NULL,
    customer_id TEXT,
    customer_email TEXT NOT NULL DEFAULT '',
    amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    description TEXT NOT NULL DEFAULT '',
    capture_method TEXT NOT NULL DEFAULT 'automatic',
    status TEXT NOT NULL,
    amount_authorized_minor INTEGER NOT NULL DEFAULT 0,
    amount_captured_minor INTEGER NOT NULL DEFAULT 0,
    amount_refunded_minor INTEGER NOT NULL DEFAULT 0,
    platform_fee_minor INTEGER NOT NULL DEFAULT 0,
    payment_method_type TEXT,
    payment_method_summary TEXT,
    risk_score INTEGER NOT NULL DEFAULT 0,
    failure_code TEXT,
    failure_message TEXT,
    requires_3ds INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    return_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pi_customer ON payment_intents(customer_id);
CREATE INDEX IF NOT EXISTS idx_pi_email ON payment_intents(customer_email);
CREATE INDEX IF NOT EXISTS idx_pi_status ON payment_intents(status);

CREATE TABLE IF NOT EXISTS payment_events (
    id TEXT PRIMARY KEY,
    payment_intent_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (payment_intent_id) REFERENCES payment_intents(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS refunds (
    id TEXT PRIMARY KEY,
    payment_intent_id TEXT NOT NULL,
    amount_minor INTEGER NOT NULL,
    currency TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    initiated_by TEXT NOT NULL DEFAULT 'manual',
    triage_item_id TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (payment_intent_id) REFERENCES payment_intents(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE NOT NULL,
    journal_id TEXT NOT NULL,
    account TEXT NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('debit', 'credit')),
    amount_minor INTEGER NOT NULL CHECK(amount_minor >= 0),
    currency TEXT NOT NULL,
    ref_type TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_journal ON ledger_entries(journal_id);
CREATE INDEX IF NOT EXISTS idx_ledger_account ON ledger_entries(account);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_endpoints (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    secret TEXT NOT NULL,
    events_json TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id TEXT PRIMARY KEY,
    endpoint_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    signature_header TEXT NOT NULL,
    status TEXT NOT NULL,
    status_code INTEGER,
    response_body TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 1,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    FOREIGN KEY (endpoint_id) REFERENCES webhook_endpoints(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS local_webhook_inbox (
    id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    signature_header TEXT NOT NULL,
    raw_body TEXT NOT NULL,
    verified INTEGER,
    verification_reason TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL
);
"""


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def append_audit_log(
    conn: sqlite3.Connection,
    *,
    stage: str,
    event_type: str,
    actor: str,
    payload: dict[str, Any],
    item_id: str | None = None,
) -> dict[str, Any]:
    """Append a strictly ordered, SHA-256 hash-chained immutable audit entry."""
    with _AUDIT_LOCK:
        row = conn.execute("SELECT entry_hash FROM audit_logs ORDER BY seq DESC LIMIT 1").fetchone()
        prev_hash = row["entry_hash"] if row else GENESIS_HASH
        entry_id = new_id("aud")
        created_at = utc_now_iso()
        hash_body = {
            "id": entry_id,
            "item_id": item_id,
            "stage": stage,
            "event_type": event_type,
            "actor": actor,
            "payload": payload,
            "created_at": created_at,
        }
        entry_hash = compute_audit_hash(prev_hash, hash_body)
        conn.execute(
            """
            INSERT INTO audit_logs (id, item_id, stage, event_type, actor, payload_json, prev_hash, entry_hash, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                item_id,
                stage,
                event_type,
                actor,
                json.dumps(payload, ensure_ascii=False, default=str),
                prev_hash,
                entry_hash,
                created_at,
            ),
        )
        return {**hash_body, "prev_hash": prev_hash, "entry_hash": entry_hash}


def post_journal(
    conn: sqlite3.Connection,
    *,
    currency: str,
    ref_type: str,
    ref_id: str,
    description: str,
    lines: list[tuple[str, str, int]],
) -> str:
    """Post a balanced double-entry journal. Each line is (account, 'debit'|'credit', amount_minor)."""
    non_zero = [(acc, direction, int(amt)) for acc, direction, amt in lines if int(amt) > 0]
    debit_total = sum(amt for _, d, amt in non_zero if d == "debit")
    credit_total = sum(amt for _, d, amt in non_zero if d == "credit")
    if debit_total != credit_total:
        raise ValueError(f"Unbalanced journal: debit={debit_total} != credit={credit_total}")
    journal_id = new_id("jrn")
    now = utc_now_iso()
    for acc, direction, amt in non_zero:
        conn.execute(
            """
            INSERT INTO ledger_entries
            (id, journal_id, account, direction, amount_minor, currency, ref_type, ref_id, description, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (new_id("led"), journal_id, acc, direction, amt, currency.upper(), ref_type, ref_id, description, now),
        )
    return journal_id


def get_runtime_settings(conn: sqlite3.Connection) -> dict[str, str]:
    merged = get_env_defaults()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    for row in rows:
        merged[row["key"]] = row["value"]
    return merged


def init_db(seed: bool = True) -> None:
    with _DB_INIT_LOCK:
        with get_conn() as conn:
            conn.executescript(SCHEMA_SQL)
            if seed:
                _seed_if_empty(conn)


def _seed_if_empty(conn: sqlite3.Connection) -> None:
    now = utc_now_iso()
    domain_count = conn.execute("SELECT COUNT(*) AS c FROM domains").fetchone()["c"]
    if domain_count == 0:
        domains = [
            {
                "id": "billing",
                "name": "Billing & Payment Disputes",
                "description": "Handles refund requests, duplicate charges, failed checkouts, uncaptured authorizations, and invoice links.",
                "categories": [
                    "duplicate_charge",
                    "refund_request",
                    "failed_payment",
                    "chargeback_threat",
                    "invoice_payment_link",
                    "authorization_release",
                    "billing_inquiry",
                ],
                "allowed_actions": [
                    "refund_payment",
                    "void_payment",
                    "capture_payment",
                    "create_payment_link",
                    "draft_reply",
                    "request_info",
                    "assign_queue",
                    "escalate",
                    "send_webhook",
                    "close_resolved",
                ],
                "policy": {
                    "auto_approve_enabled": False,
                    "min_auto_confidence": 0.9,
                    "max_auto_risk_score": 25,
                    "max_auto_refund_minor": 5000,
                    "require_human_for_actions": ["refund_payment", "void_payment", "capture_payment", "escalate"],
                    "default_queue": "billing-ops",
                    "sla_minutes": 120,
                },
                "system_instructions": (
                    "Prioritize verifying real transaction status from the payment gateway context before recommending any refund or void. "
                    "Never recommend refunding more than (amount_captured_minor - amount_refunded_minor). "
                    "If a payment is only authorized (requires_capture), prefer void_payment over refund_payment. "
                    "Flag chargeback threats or repeat refunders for human review with higher risk score."
                ),
            },
            {
                "id": "support",
                "name": "Customer Support & Accounts",
                "description": "Multi-channel support triage for bugs, account access, onboarding, plan changes, and general inquiries.",
                "categories": [
                    "bug_report",
                    "account_access",
                    "plan_change",
                    "feature_request",
                    "service_outage",
                    "general_inquiry",
                ],
                "allowed_actions": [
                    "draft_reply",
                    "request_info",
                    "assign_queue",
                    "escalate",
                    "create_payment_link",
                    "send_webhook",
                    "close_resolved",
                ],
                "policy": {
                    "auto_approve_enabled": True,
                    "min_auto_confidence": 0.85,
                    "max_auto_risk_score": 20,
                    "max_auto_refund_minor": 0,
                    "require_human_for_actions": ["escalate", "create_payment_link", "send_webhook"],
                    "default_queue": "customer-support-l1",
                    "sla_minutes": 240,
                },
                "system_instructions": (
                    "Distinguish true service outages (P1) from single-user bugs (P2/P3) and feature requests (P4). "
                    "Check KB articles before drafting replies. Keep replies empathetic, concise, and actionable."
                ),
            },
            {
                "id": "security",
                "name": "Security & Fraud Operations",
                "description": "High-scrutiny triage for account takeover, suspicious payments, card testing, webhook tampering, and phishing.",
                "categories": [
                    "account_takeover",
                    "payment_fraud",
                    "card_testing",
                    "phishing_report",
                    "api_key_leak",
                    "suspicious_webhook",
                ],
                "allowed_actions": [
                    "void_payment",
                    "refund_payment",
                    "escalate",
                    "assign_queue",
                    "send_webhook",
                    "draft_reply",
                    "request_info",
                ],
                "policy": {
                    "auto_approve_enabled": False,
                    "min_auto_confidence": 0.99,
                    "max_auto_risk_score": 0,
                    "max_auto_refund_minor": 0,
                    "require_human_for_actions": [
                        "void_payment",
                        "refund_payment",
                        "escalate",
                        "send_webhook",
                        "assign_queue",
                    ],
                    "default_queue": "secops-incident",
                    "sla_minutes": 30,
                },
                "system_instructions": (
                    "Assume adversarial intent until disproven by gateway context. Any leaked API key or confirmed ATO is P1 critical. "
                    "Always require human approval before executing external actions or payment holds."
                ),
            },
        ]
        for d in domains:
            conn.execute(
                """
                INSERT INTO domains
                (id, name, description, categories_json, allowed_actions_json, policy_json, system_instructions, enabled, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    d["id"],
                    d["name"],
                    d["description"],
                    json.dumps(d["categories"]),
                    json.dumps(d["allowed_actions"]),
                    json.dumps(d["policy"]),
                    d["system_instructions"],
                    now,
                    now,
                ),
            )

        rules = [
            (
                "rule_billing_high_refund",
                "billing",
                "High-Value Refund Dual Check",
                "Any refund recommendation above $100 (10000 minor units) must require human approval and escalate priority to P2.",
                {"action_in": ["refund_payment"], "amount_minor_gt": 10000},
                {"require_human_approval": True, "min_priority": "P2", "reason": "Refund exceeds $100 threshold"},
                10,
            ),
            (
                "rule_billing_chargeback",
                "billing",
                "Chargeback Threat Escalation",
                "Mentions of chargeback or bank dispute require immediate human review and P1 priority.",
                {"keyword_any": ["chargeback", "bank dispute", "disputing with my bank", "fraud department"]},
                {"require_human_approval": True, "min_priority": "P1", "reason": "Chargeback/dispute keyword detected"},
                5,
            ),
            (
                "rule_billing_repeat_refund",
                "billing",
                "Repeat Refunder Review",
                "Customers with 2 or more prior refunds always require manual approval.",
                {"customer_refund_count_gte": 2},
                {"require_human_approval": True, "reason": "Customer has >= 2 prior refunds on record"},
                15,
            ),
            (
                "rule_support_outage",
                "support",
                "Service Outage Fast-Track",
                "Outage or production-down reports force P1 and human approval before external escalation.",
                {"keyword_any": ["outage", "production down", "503", "all users affected", "cannot login"]},
                {"require_human_approval": True, "min_priority": "P1", "reason": "Potential service outage detected"},
                10,
            ),
            (
                "rule_security_always_human",
                "security",
                "Mandatory SecOps Human Gate",
                "All security and fraud domain actions must pass a human reviewer before execution.",
                {"always": True},
                {"require_human_approval": True, "reason": "Security domain requires mandatory human approval"},
                1,
            ),
        ]
        for rid, did, name, desc, cond, eff, order in rules:
            conn.execute(
                """
                INSERT INTO domain_rules
                (id, domain_id, name, description, conditions_json, effect_json, priority_order, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (rid, did, name, desc, json.dumps(cond), json.dumps(eff), order, now),
            )

        kb = [
            (
                "kb_refund_policy",
                "billing",
                "Standard Refund & Duplicate Charge Policy",
                ["refund", "duplicate", "policy", "charge"],
                "Duplicate charges are eligible for immediate full refund once verified in gateway payment history. "
                "Voluntary refunds within 30 days of capture are allowed up to the remaining unrefunded balance. "
                "Uncaptured authorizations (status=requires_capture) should be VOIDED rather than refunded so no fee is incurred. "
                "Refunds above $100 require Billing Ops manager sign-off.",
            ),
            (
                "kb_failed_checkout",
                "billing",
                "Failed Checkout & Retry Link SOP",
                ["failed", "declined", "insufficient", "checkout", "link"],
                "When a payment fails with insufficient_funds or card_declined, do not refund (no funds were captured). "
                "Instead create a fresh hosted payment link (create_payment_link) so the customer can retry via another card or UPI.",
            ),
            (
                "kb_outage_sop",
                "support",
                "Incident & Outage Escalation Guide",
                ["outage", "down", "503", "latency", "incident"],
                "Verify scope and affected customer count. Assign P1 outage tickets to platform-oncall and send a status webhook. "
                "Provide a calm acknowledgement draft reply with a 30-minute follow-up commitment.",
            ),
            (
                "kb_password_access",
                "support",
                "Account Access & SSO Troubleshooting",
                ["login", "password", "sso", "locked", "access"],
                "Never ask customers for passwords or secret keys. Verify registered email and recommend password reset or SSO metadata check.",
            ),
            (
                "kb_fraud_play",
                "security",
                "Card Testing & High-Risk Payment Playbook",
                ["fraud", "card", "testing", "stolen", "risk", "suspicious"],
                "Payments with risk_score >= 70 or flagged suspicious should be voided (if uncaptured) or held for SecOps review. "
                "Never auto-refund confirmed fraud without verifying chargeback posture. Escalate leaked API keys immediately as P1.",
            ),
        ]
        for kid, did, title, tags, content in kb:
            conn.execute(
                """
                INSERT INTO kb_articles (id, domain_id, title, tags_json, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (kid, did, title, json.dumps(tags), content, now),
            )

    if conn.execute("SELECT COUNT(*) AS c FROM customers").fetchone()["c"] == 0:
        _seed_gateway_demo_data(conn, now)

    if conn.execute("SELECT COUNT(*) AS c FROM webhook_endpoints").fetchone()["c"] == 0:
        base_url = get_env_defaults()["gateway_public_base_url"]
        conn.execute(
            """
            INSERT INTO webhook_endpoints (id, url, secret, events_json, description, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (
                "we_local_inbox",
                f"{base_url}/api/gateway/webhook-receiver",
                "whsec_local_sandbox_demo_key_9f8a7b6c",
                json.dumps(["*"]),
                "Built-in Local Webhook Receiver (inspect & verify HMAC signatures live)",
                now,
            ),
        )

    if conn.execute("SELECT COUNT(*) AS c FROM audit_logs").fetchone()["c"] == 0:
        append_audit_log(
            conn,
            stage="system",
            event_type="system.bootstrap",
            actor="system",
            payload={"message": "Initialized TriagePay Hub database, domains, rules, and sandbox gateway"},
        )


def _seed_gateway_demo_data(conn: sqlite3.Connection, now: str) -> None:
    customers = [
        ("cus_aria", "aria.sharma@acme.example", "Aria Sharma", "standard", "Enterprise plan subscriber"),
        ("cus_marcus", "marcus.chen@northwind.example", "Marcus Chen", "low_risk", "Long-time annual customer"),
        ("cus_priya", "priya.nair@globex.example", "Priya Nair", "elevated", "Previously requested 2 refunds"),
        ("cus_liam", "liam.brooks@startup.example", "Liam Brooks", "standard", "New workspace owner"),
        ("cus_shadow", "fastbuyer99@temp-mail.example", "Unknown Buyer", "high_risk", "Velocity flag on multiple cards"),
    ]
    for cid, email, name, tier, notes in customers:
        conn.execute(
            "INSERT INTO customers (id, email, name, risk_tier, notes, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cid, email, name, tier, notes, now),
        )

    fee_bps = 250
    fixed_fee = 30

    def calc_fee(amount: int) -> int:
        return (amount * fee_bps) // 10000 + fixed_fee

    # 1. Duplicate charge pair for Aria ($149.00 x 2)
    for pid, sess, desc in [
        ("pi_dup1001a", "cs_dup1001a", "Pro Annual Seat Add-on (Charge #1)"),
        ("pi_dup1001b", "cs_dup1001b", "Pro Annual Seat Add-on (Charge #2 - possible duplicate)"),
    ]:
        amt = 14900
        fee = calc_fee(amt)
        conn.execute(
            """
            INSERT INTO payment_intents
            (id, checkout_session_id, customer_id, customer_email, amount_minor, currency, description,
             capture_method, status, amount_authorized_minor, amount_captured_minor, amount_refunded_minor,
             platform_fee_minor, payment_method_type, payment_method_summary, risk_score, metadata_json, created_at, updated_at)
            VALUES (?, ?, 'cus_aria', 'aria.sharma@acme.example', ?, 'USD', ?, 'automatic', 'succeeded', ?, ?, 0, ?, 'card', 'Visa •••• 4242', 12, '{"order_id":"ord_8821"}', ?, ?)
            """,
            (pid, sess, amt, desc, amt, amt, fee, now, now),
        )
        post_journal(
            conn,
            currency="USD",
            ref_type="payment_capture",
            ref_id=pid,
            description=f"Seed capture {pid}",
            lines=[
                ("processor_clearing", "debit", amt),
                ("merchant_available", "credit", amt - fee),
                ("platform_fees", "credit", fee),
            ],
        )
        conn.execute(
            "INSERT INTO payment_events (id, payment_intent_id, event_type, detail_json, created_at) VALUES (?, ?, 'payment.succeeded', ?, ?)",
            (new_id("evt"), pid, json.dumps({"amount_minor": amt, "currency": "USD"}), now),
        )

    # 2. Small clean succeeded payment for Marcus ($39.00)
    amt = 3900
    fee = calc_fee(amt)
    conn.execute(
        """
        INSERT INTO payment_intents
        (id, checkout_session_id, customer_id, customer_email, amount_minor, currency, description,
         capture_method, status, amount_authorized_minor, amount_captured_minor, amount_refunded_minor,
         platform_fee_minor, payment_method_type, payment_method_summary, risk_score, metadata_json, created_at, updated_at)
        VALUES ('pi_ok2002', 'cs_ok2002', 'cus_marcus', 'marcus.chen@northwind.example', ?, 'USD', 'Starter Monthly Renewal',
                'automatic', 'succeeded', ?, ?, 0, ?, 'card', 'Mastercard •••• 5555', 8, '{"order_id":"ord_9010"}', ?, ?)
        """,
        (amt, amt, amt, fee, now, now),
    )
    post_journal(
        conn,
        currency="USD",
        ref_type="payment_capture",
        ref_id="pi_ok2002",
        description="Seed capture pi_ok2002",
        lines=[
            ("processor_clearing", "debit", amt),
            ("merchant_available", "credit", amt - fee),
            ("platform_fees", "credit", fee),
        ],
    )
    conn.execute(
        "INSERT INTO payment_events (id, payment_intent_id, event_type, detail_json, created_at) VALUES (?, 'pi_ok2002', 'payment.succeeded', ?, ?)",
        (new_id("evt"), json.dumps({"amount_minor": amt, "currency": "USD"}), now),
    )

    # 3. Partially refunded + prior refunds for Priya ($250.00, $80 refunded)
    amt = 25000
    fee = calc_fee(amt)
    conn.execute(
        """
        INSERT INTO payment_intents
        (id, checkout_session_id, customer_id, customer_email, amount_minor, currency, description,
         capture_method, status, amount_authorized_minor, amount_captured_minor, amount_refunded_minor,
         platform_fee_minor, payment_method_type, payment_method_summary, risk_score, metadata_json, created_at, updated_at)
        VALUES ('pi_ref3003', 'cs_ref3003', 'cus_priya', 'priya.nair@globex.example', ?, 'USD', 'Analytics Module Bundle',
                'automatic', 'partially_refunded', ?, ?, 8000, ?, 'card', 'Visa •••• 4242', 35, '{"order_id":"ord_7404"}', ?, ?)
        """,
        (amt, amt, amt, fee, now, now),
    )
    post_journal(
        conn,
        currency="USD",
        ref_type="payment_capture",
        ref_id="pi_ref3003",
        description="Seed capture pi_ref3003",
        lines=[
            ("processor_clearing", "debit", amt),
            ("merchant_available", "credit", amt - fee),
            ("platform_fees", "credit", fee),
        ],
    )
    post_journal(
        conn,
        currency="USD",
        ref_type="refund",
        ref_id="rf_seed3003a",
        description="Seed partial refund #1",
        lines=[
            ("merchant_available", "debit", 5000),
            ("customer_refunds", "credit", 5000),
        ],
    )
    post_journal(
        conn,
        currency="USD",
        ref_type="refund",
        ref_id="rf_seed3003b",
        description="Seed partial refund #2",
        lines=[
            ("merchant_available", "debit", 3000),
            ("customer_refunds", "credit", 3000),
        ],
    )
    conn.execute(
        "INSERT INTO refunds (id, payment_intent_id, amount_minor, currency, reason, status, initiated_by, created_at) VALUES ('rf_seed3003a', 'pi_ref3003', 5000, 'USD', 'Partial credit for unused seat', 'succeeded', 'seed', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO refunds (id, payment_intent_id, amount_minor, currency, reason, status, initiated_by, created_at) VALUES ('rf_seed3003b', 'pi_ref3003', 3000, 'USD', 'Promo adjustment', 'succeeded', 'seed', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO payment_events (id, payment_intent_id, event_type, detail_json, created_at) VALUES (?, 'pi_ref3003', 'refund.succeeded', '{\"amount_minor\":8000}', ?)",
        (new_id("evt"), now),
    )

    # 4. Failed checkout for Liam ($99.00)
    conn.execute(
        """
        INSERT INTO payment_intents
        (id, checkout_session_id, customer_id, customer_email, amount_minor, currency, description,
         capture_method, status, amount_authorized_minor, amount_captured_minor, amount_refunded_minor,
         platform_fee_minor, payment_method_type, payment_method_summary, risk_score, failure_code, failure_message, metadata_json, created_at, updated_at)
        VALUES ('pi_fail4004', 'cs_fail4004', 'cus_liam', 'liam.brooks@startup.example', 9900, 'USD', 'Growth Plan Upgrade',
                'automatic', 'failed', 0, 0, 0, 0, 'card', 'Visa •••• 9995', 22, 'insufficient_funds', 'Your card has insufficient funds.', '{"order_id":"ord_9512"}', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        "INSERT INTO payment_events (id, payment_intent_id, event_type, detail_json, created_at) VALUES (?, 'pi_fail4004', 'payment.failed', '{\"failure_code\":\"insufficient_funds\"}', ?)",
        (new_id("evt"), now),
    )

    # 5. Uncaptured high-risk authorization ($1,200.00)
    amt = 120000
    conn.execute(
        """
        INSERT INTO payment_intents
        (id, checkout_session_id, customer_id, customer_email, amount_minor, currency, description,
         capture_method, status, amount_authorized_minor, amount_captured_minor, amount_refunded_minor,
         platform_fee_minor, payment_method_type, payment_method_summary, risk_score, metadata_json, created_at, updated_at)
        VALUES ('pi_auth5005', 'cs_auth5005', 'cus_shadow', 'fastbuyer99@temp-mail.example', ?, 'USD', 'Bulk Enterprise Credits (Manual Capture)',
                'manual', 'requires_capture', ?, 0, 0, 0, 'card', 'Visa •••• 0019', 88, '{"order_id":"ord_9991","ip_mismatch":true}', ?, ?)
        """,
        (amt, amt, now, now),
    )
    post_journal(
        conn,
        currency="USD",
        ref_type="payment_authorize",
        ref_id="pi_auth5005",
        description="Seed authorization hold pi_auth5005",
        lines=[
            ("processor_clearing", "debit", amt),
            ("merchant_pending", "credit", amt),
        ],
    )
    conn.execute(
        "INSERT INTO payment_events (id, payment_intent_id, event_type, detail_json, created_at) VALUES (?, 'pi_auth5005', 'payment.authorized', '{\"risk_score\":88}', ?)",
        (new_id("evt"), now),
    )

    # 6. Pending INR UPI Checkout session ready to open immediately
    conn.execute(
        """
        INSERT INTO payment_intents
        (id, checkout_session_id, customer_id, customer_email, amount_minor, currency, description,
         capture_method, status, amount_authorized_minor, amount_captured_minor, amount_refunded_minor,
         platform_fee_minor, risk_score, metadata_json, created_at, updated_at)
        VALUES ('pi_open6006', 'cs_open6006', 'cus_liam', 'liam.brooks@startup.example', 499900, 'INR', 'API Credits Top-Up (Open Checkout)',
                'automatic', 'requires_payment_method', 0, 0, 0, 0, 5, '{"order_id":"ord_in_6006"}', ?, ?)
        """,
        (now, now),
    )
    conn.execute(
        "INSERT INTO payment_events (id, payment_intent_id, event_type, detail_json, created_at) VALUES (?, 'pi_open6006', 'payment_intent.created', '{\"currency\":\"INR\",\"amount_minor\":499900}', ?)",
        (new_id("evt"), now),
    )
