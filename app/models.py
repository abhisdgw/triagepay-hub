from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


# ---------- Pipeline Structured Outputs ----------

class PlanStep(BaseModel):
    step: str
    rationale: str
    context_tool: str = ""


class ContextLookupRequest(BaseModel):
    tool: Literal[
        "transaction_detail",
        "customer_payments",
        "refund_history",
        "similar_tickets",
        "domain_kb",
        "ledger_snapshot",
        "webhook_history",
    ]
    target: str = ""
    reason: str = ""


class PlanOutput(BaseModel):
    summary: str
    suspected_category: str
    steps: list[PlanStep] = Field(default_factory=list)
    context_lookups: list[ContextLookupRequest] = Field(default_factory=list)
    risk_hypotheses: list[str] = Field(default_factory=list)


class RecommendedAction(BaseModel):
    type: str
    parameters: dict[str, Any] = Field(default_factory=dict)


class DecisionOutput(BaseModel):
    category: str
    priority: Literal["P1", "P2", "P3", "P4"] = "P3"
    severity: Literal["critical", "high", "medium", "low"] = "medium"
    confidence: float = Field(ge=0.0, le=1.0, default=0.5)
    risk_score: int = Field(ge=0, le=100, default=30)
    recommended_action: RecommendedAction
    rationale: str
    policy_citations: list[str] = Field(default_factory=list)
    customer_reply_draft: str = ""
    alternatives: list[str] = Field(default_factory=list)


# ---------- API Request Schemas ----------

class TriageSubmitRequest(BaseModel):
    domain_id: str = "billing"
    source: str = "support_form"
    subject: str = Field(default="", max_length=300)
    body: str = Field(min_length=1, max_length=20000)
    sender_email: str = ""
    sender_name: str = ""
    customer_id: str = ""
    transaction_id: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "modify_approve", "reject"]
    reviewer: str = Field(default="operator", min_length=1, max_length=120)
    note: str = ""
    modified_action: RecommendedAction | None = None


class RerunRequest(BaseModel):
    from_stage: Literal["plan", "decide"] = "plan"
    guidance: str = ""


class DomainCreateRequest(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,40}$")
    name: str = Field(min_length=2, max_length=120)
    description: str = ""
    categories: list[str] = Field(min_length=1)
    allowed_actions: list[str] = Field(min_length=1)
    policy: dict[str, Any] = Field(default_factory=dict)
    system_instructions: str = ""
    enabled: bool = True


class DomainUpdateRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    categories: list[str] | None = None
    allowed_actions: list[str] | None = None
    policy: dict[str, Any] | None = None
    system_instructions: str | None = None
    enabled: bool | None = None


class RuleCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str = ""
    conditions: dict[str, Any]
    effect: dict[str, Any]
    priority_order: int = 100
    enabled: bool = True


class KBArticleCreateRequest(BaseModel):
    title: str = Field(min_length=2, max_length=160)
    tags: list[str] = Field(default_factory=list)
    content: str = Field(min_length=5, max_length=10000)


class SettingsUpdateRequest(BaseModel):
    llm_provider: Literal["gemini", "openai", "anthropic", "openai_compatible"] | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    llm_base_url: str | None = None
    llm_temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    llm_timeout_seconds: int | None = Field(default=None, ge=5, le=180)
    gateway_platform_fee_bps: int | None = Field(default=None, ge=0, le=2000)
    gateway_fixed_fee_minor: int | None = Field(default=None, ge=0, le=5000)
    gateway_public_base_url: str | None = None
    auto_triage_failed_payments: bool | None = None


# ---------- Payment Gateway Request Schemas ----------

class PaymentIntentCreateRequest(BaseModel):
    amount_minor: int = Field(gt=0, le=100_000_000)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    customer_id: str = ""
    customer_email: str = ""
    customer_name: str = ""
    description: str = ""
    capture_method: Literal["automatic", "manual"] = "automatic"
    return_url: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class CheckoutPayRequest(BaseModel):
    method_type: Literal["card", "upi", "netbanking", "wallet"] = "card"
    card_number: str = ""
    exp_month: int | None = None
    exp_year: int | None = None
    cvc: str = ""
    cardholder_name: str = ""
    upi_vpa: str = ""
    bank_code: str = ""
    wallet_provider: str = ""
    otp: str = ""


class CaptureRequest(BaseModel):
    amount_minor: int | None = Field(default=None, gt=0)


class RefundRequest(BaseModel):
    amount_minor: int | None = Field(default=None, gt=0)
    reason: str = "requested_by_customer"
    initiated_by: str = "manual"
    triage_item_id: str | None = None


class WebhookEndpointCreateRequest(BaseModel):
    url: str = Field(min_length=7, max_length=500)
    events: list[str] = Field(default_factory=lambda: ["*"])
    description: str = ""
    secret: str = ""
    enabled: bool = True


class WebhookVerifyRequest(BaseModel):
    secret: str
    raw_body: str
    signature_header: str
    tolerance_seconds: int = 300
