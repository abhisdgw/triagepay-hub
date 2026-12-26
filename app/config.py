from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DEFAULT_DB_PATH = BASE_DIR / "data" / "triage_pay.db"

PROVIDER_DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-sonnet-latest",
    "openai_compatible": "llama-3.3-70b-versatile",
}


def get_db_path() -> Path:
    raw = os.getenv("DB_PATH", "").strip()
    if not raw:
        return DEFAULT_DB_PATH
    p = Path(raw)
    return p if p.is_absolute() else (BASE_DIR / p)


def get_env_defaults() -> dict[str, str]:
    provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower() or "gemini"
    default_model = PROVIDER_DEFAULT_MODELS.get(provider, "gemini-2.5-flash")
    return {
        "llm_provider": provider,
        "llm_api_key": os.getenv("LLM_API_KEY", "").strip(),
        "llm_model": os.getenv("LLM_MODEL", "").strip() or default_model,
        "llm_base_url": os.getenv("LLM_BASE_URL", "").strip(),
        "llm_temperature": os.getenv("LLM_TEMPERATURE", "0.1").strip() or "0.1",
        "llm_timeout_seconds": os.getenv("LLM_TIMEOUT_SECONDS", "45").strip() or "45",
        "gateway_platform_fee_bps": os.getenv("GATEWAY_PLATFORM_FEE_BPS", "250").strip() or "250",
        "gateway_fixed_fee_minor": os.getenv("GATEWAY_FIXED_FEE_MINOR", "30").strip() or "30",
        "gateway_public_base_url": os.getenv("GATEWAY_PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/"),
        "webhook_timeout_seconds": os.getenv("WEBHOOK_TIMEOUT_SECONDS", "8").strip() or "8",
        "auto_triage_failed_payments": "false",
    }
