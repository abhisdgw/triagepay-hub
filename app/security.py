from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any

GENESIS_HASH = "0" * 64


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256_hex(value: str | bytes) -> str:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(raw).hexdigest()


def compute_audit_hash(prev_hash: str, entry_payload: dict[str, Any]) -> str:
    return sha256_hex(f"{prev_hash}|{canonical_json(entry_payload)}")


def sign_webhook_payload(secret: str, raw_body: bytes | str, timestamp: int | None = None) -> tuple[str, int]:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    body_str = raw_body.decode("utf-8") if isinstance(raw_body, bytes) else raw_body
    signed_content = f"{ts}.{body_str}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), signed_content, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}", ts


def verify_webhook_signature(
    secret: str,
    raw_body: bytes | str,
    signature_header: str,
    tolerance_seconds: int = 300,
) -> dict[str, Any]:
    try:
        parts = dict(item.split("=", 1) for item in signature_header.split(",") if "=" in item)
        ts = int(parts["t"])
        provided_sig = parts["v1"].strip()
    except Exception:
        return {"valid": False, "reason": "Malformed signature header (expected t=...,v1=...)"}

    if tolerance_seconds > 0 and abs(int(time.time()) - ts) > tolerance_seconds:
        return {"valid": False, "reason": "Timestamp outside replay tolerance window", "timestamp": ts}

    expected_header, _ = sign_webhook_payload(secret, raw_body, timestamp=ts)
    expected_sig = expected_header.split("v1=", 1)[1]
    ok = hmac.compare_digest(provided_sig, expected_sig)
    return {
        "valid": ok,
        "reason": "Signature verified" if ok else "HMAC digest mismatch",
        "timestamp": ts,
    }


def mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 8:
        return "*" * len(secret)
    return f"{secret[:4]}...{secret[-4:]}"


def luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
_API_KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,}|whsec_[0-9A-Za-z_\-]{10,}|pk_live_[0-9A-Za-z]{10,})\b"
)
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-\._~\+\/]+=*")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CVV_RE = re.compile(r"(?i)\b(cvv|cvc|security code)\s*[:=#]?\s*(\d{3,4})\b")
_PASSWORD_RE = re.compile(r"(?i)\b(password|passwd|pwd)\s*[:=]\s*(\S+)")


def redact_sensitive_data(text: str) -> tuple[str, list[dict[str, str]]]:
    """Mask PANs (Luhn-checked), CVVs, SSNs, passwords, and API keys before LLM calls & storage."""
    redactions: list[dict[str, str]] = []

    def _replace_card(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = re.sub(r"\D", "", raw)
        if luhn_valid(digits):
            last4 = digits[-4:]
            redactions.append({"type": "payment_card", "masked": f"****{last4}"})
            return f"[REDACTED_CARD:****{last4}]"
        return raw

    text = _CARD_CANDIDATE_RE.sub(_replace_card, text)

    def _replace_cvv(match: re.Match[str]) -> str:
        redactions.append({"type": "cvv", "masked": "***"})
        return f"{match.group(1)}: [REDACTED_CVV]"

    text = _CVV_RE.sub(_replace_cvv, text)

    def _replace_key(match: re.Match[str]) -> str:
        val = match.group(0)
        redactions.append({"type": "secret_key", "masked": mask_secret(val)})
        return "[REDACTED_SECRET]"

    text = _API_KEY_RE.sub(_replace_key, text)
    text = _BEARER_RE.sub(lambda m: (redactions.append({"type": "bearer_token", "masked": "***"}) or f"{m.group(1)}[REDACTED_TOKEN]"), text)

    def _replace_ssn(_match: re.Match[str]) -> str:
        redactions.append({"type": "ssn", "masked": "***-**-****"})
        return "[REDACTED_SSN]"

    text = _SSN_RE.sub(_replace_ssn, text)

    def _replace_pwd(match: re.Match[str]) -> str:
        redactions.append({"type": "password", "masked": "***"})
        return f"{match.group(1)}=[REDACTED_PASSWORD]"

    text = _PASSWORD_RE.sub(_replace_pwd, text)
    return text, redactions
