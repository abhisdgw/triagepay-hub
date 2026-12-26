from __future__ import annotations

from typing import Any
from fastapi import APIRouter

from app.config import PROVIDER_DEFAULT_MODELS
from app.db import append_audit_log, get_conn, get_runtime_settings
from app.llm import LLMCallError, LLMNotConfiguredError, call_llm_json, list_available_models
from app.models import SettingsUpdateRequest
from app.security import mask_secret, utc_now_iso

router = APIRouter(prefix="/api", tags=["settings"])


def _public_settings(merged: dict[str, str]) -> dict[str, Any]:
    raw_key = merged.get("llm_api_key", "")
    return {
        "llm_provider": merged.get("llm_provider", "gemini"),
        "llm_model": merged.get("llm_model", "gemini-3.8-flash"),
        "llm_base_url": merged.get("llm_base_url", ""),
        "llm_temperature": float(merged.get("llm_temperature") or 0.1),
        "llm_timeout_seconds": int(merged.get("llm_timeout_seconds") or 45),
        "has_api_key": bool(raw_key.strip()),
        "api_key_masked": mask_secret(raw_key.strip()),
        "provider_default_models": PROVIDER_DEFAULT_MODELS,
        "gateway_platform_fee_bps": int(merged.get("gateway_platform_fee_bps") or 250),
        "gateway_fixed_fee_minor": int(merged.get("gateway_fixed_fee_minor") or 30),
        "gateway_public_base_url": merged.get("gateway_public_base_url", "http://127.0.0.1:8000"),
        "auto_triage_failed_payments": merged.get("auto_triage_failed_payments", "false").lower() == "true",
    }


@router.get("/dashboard/summary")
def dashboard_summary() -> dict[str, Any]:
    with get_conn() as conn:
        merged = get_runtime_settings(conn)
        triage_counts = {
            r["status"]: r["c"]
            for r in conn.execute("SELECT status, COUNT(*) AS c FROM triage_items GROUP BY status").fetchall()
        }
        tokens = int(conn.execute("SELECT COALESCE(SUM(llm_tokens_total), 0) AS t FROM triage_items").fetchone()["t"])
        payments_total = int(conn.execute("SELECT COUNT(*) AS c FROM payment_intents").fetchone()["c"])
        pending_approvals = int(conn.execute("SELECT COUNT(*) AS c FROM triage_approvals WHERE status = 'pending'").fetchone()["c"])
        audit_count = int(conn.execute("SELECT COUNT(*) AS c FROM audit_logs").fetchone()["c"])
        domains_count = int(conn.execute("SELECT COUNT(*) AS c FROM domains").fetchone()["c"])
        return {
            "llm_configured": bool((merged.get("llm_api_key") or "").strip()),
            "llm_provider": merged.get("llm_provider", "gemini"),
            "llm_model": merged.get("llm_model", "gemini-3.8-flash"),
            "triage_counts": triage_counts,
            "triage_total": sum(triage_counts.values()),
            "pending_approvals": pending_approvals,
            "llm_tokens_total": tokens,
            "payments_total": payments_total,
            "audit_count": audit_count,
            "domains_count": domains_count,
        }


@router.get("/settings")
def get_settings() -> dict[str, Any]:
    with get_conn() as conn:
        return _public_settings(get_runtime_settings(conn))


@router.put("/settings")
def update_settings(req: SettingsUpdateRequest) -> dict[str, Any]:
    now = utc_now_iso()
    updates: dict[str, str] = {}
    if req.llm_provider is not None:
        updates["llm_provider"] = req.llm_provider
    if req.llm_api_key is not None and req.llm_api_key.strip() != "":
        updates["llm_api_key"] = req.llm_api_key.strip()
    if req.llm_model is not None:
        updates["llm_model"] = req.llm_model.strip()
    if req.llm_base_url is not None:
        updates["llm_base_url"] = req.llm_base_url.strip().rstrip("/")
    if req.llm_temperature is not None:
        updates["llm_temperature"] = str(req.llm_temperature)
    if req.llm_timeout_seconds is not None:
        updates["llm_timeout_seconds"] = str(req.llm_timeout_seconds)
    if req.gateway_platform_fee_bps is not None:
        updates["gateway_platform_fee_bps"] = str(req.gateway_platform_fee_bps)
    if req.gateway_fixed_fee_minor is not None:
        updates["gateway_fixed_fee_minor"] = str(req.gateway_fixed_fee_minor)
    if req.gateway_public_base_url is not None:
        updates["gateway_public_base_url"] = req.gateway_public_base_url.strip().rstrip("/")
    if req.auto_triage_failed_payments is not None:
        updates["auto_triage_failed_payments"] = "true" if req.auto_triage_failed_payments else "false"

    with get_conn() as conn:
        for k, v in updates.items():
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (k, v, now),
            )
        safe_keys = [k for k in updates if k != "llm_api_key"]
        if "llm_api_key" in updates:
            safe_keys.append("llm_api_key(updated)")
        append_audit_log(conn, stage="config", event_type="settings.updated", actor="operator", payload={"keys": safe_keys})
        return _public_settings(get_runtime_settings(conn))


@router.post("/settings/test-llm")
def test_llm_connection() -> dict[str, Any]:
    with get_conn() as conn:
        merged = get_runtime_settings(conn)
    try:
        res = call_llm_json(
            settings=merged,
            system_prompt='Respond ONLY with JSON: {"ok": true, "greeting": "ready"}',
            user_prompt="Ping test from TriagePay Hub",
            stage="ping",
        )
        return {
            "ok": True,
            "provider": res.provider,
            "model": res.model,
            "latency_ms": res.latency_ms,
            "tokens": res.prompt_tokens + res.completion_tokens,
            "sample": res.data,
        }
    except (LLMNotConfiguredError, LLMCallError) as exc:
        return {"ok": False, "error": str(exc)}


@router.get("/settings/models")
def get_available_models() -> dict[str, Any]:
    with get_conn() as conn:
        merged = get_runtime_settings(conn)
    try:
        models = list_available_models(merged)
        return {"ok": True, "provider": merged.get("llm_provider", "gemini"), "models": models}
    except (LLMNotConfiguredError, LLMCallError) as exc:
        return {"ok": False, "error": str(exc), "models": []}
