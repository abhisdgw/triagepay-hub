from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from app.config import PROVIDER_DEFAULT_MODELS


class LLMNotConfiguredError(RuntimeError):
    """Raised when an AI-first stage runs without an LLM API key configured."""


class LLMCallError(RuntimeError):
    """Raised when the upstream LLM provider returns an error or invalid JSON."""


@dataclass
class LLMResult:
    data: dict[str, Any]
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    raw_text: str


# Optional test hook for injecting a deterministic fake LLM runner during pytest without monkeypatching httpx
_TEST_LLM_HOOK: Callable[[str, str, dict[str, Any]], LLMResult] | None = None


def set_test_llm_hook(hook: Callable[[str, str, dict[str, Any]], LLMResult] | None) -> None:
    global _TEST_LLM_HOOK
    _TEST_LLM_HOOK = hook


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError as exc:
            raise LLMCallError(f"Model output contained invalid JSON: {exc}") from exc
    raise LLMCallError(f"Expected JSON object from LLM, got: {cleaned[:300]}")


def call_llm_json(
    *,
    settings: dict[str, str],
    system_prompt: str,
    user_prompt: str,
    stage: str = "generic",
) -> LLMResult:
    if _TEST_LLM_HOOK is not None:
        return _TEST_LLM_HOOK(stage, system_prompt, {"user_prompt": user_prompt, "settings": settings})

    provider = (settings.get("llm_provider") or "gemini").strip().lower()
    api_key = (settings.get("llm_api_key") or "").strip()
    model = (settings.get("llm_model") or "").strip() or PROVIDER_DEFAULT_MODELS.get(provider, "gemini-3.8-flash")
    base_url = (settings.get("llm_base_url") or "").strip().rstrip("/")
    temperature = float(settings.get("llm_temperature") or 0.1)
    timeout = float(settings.get("llm_timeout_seconds") or 45)

    if not api_key:
        raise LLMNotConfiguredError(
            f"No API key configured for provider '{provider}'. Configure LLM_API_KEY in .env or open the Settings tab."
        )

    start = time.perf_counter()
    if provider == "gemini":
        result = _call_gemini(api_key, model, system_prompt, user_prompt, temperature, timeout, base_url)
    elif provider in ("openai", "openai_compatible"):
        result = _call_openai(provider, api_key, model, system_prompt, user_prompt, temperature, timeout, base_url)
    elif provider == "anthropic":
        result = _call_anthropic(api_key, model, system_prompt, user_prompt, temperature, timeout, base_url)
    else:
        raise LLMNotConfiguredError(f"Unsupported LLM provider: {provider}")

    result.latency_ms = int((time.perf_counter() - start) * 1000)
    return result


def _call_gemini(
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    timeout: float,
    base_url: str,
) -> LLMResult:
    clean_model = model.removeprefix("models/").strip() or "gemini-3.8-flash"
    root = base_url or "https://generativelanguage.googleapis.com"
    url = f"{root}/v1beta/models/{clean_model}:generateContent"
    gen_config: dict[str, Any] = {"responseMimeType": "application/json"}
    if "flash-lite" not in clean_model.lower():
        gen_config["temperature"] = temperature
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": gen_config,
    }
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise LLMCallError(f"Gemini request failed: {exc}") from exc

    if resp.status_code >= 400:
        hint = ""
        if resp.status_code == 404:
            hint = " (Model may be retired or misspelled — click 'Fetch Models' in Settings, or use gemini-3.8-flash / gemini-3.5-flash-lite.)"
        elif resp.status_code == 400 and "API key" in resp.text:
            hint = " (Verify your Gemini API key from https://aistudio.google.com/apikey with no extra spaces.)"
        raise LLMCallError(f"Gemini HTTP {resp.status_code}: {resp.text[:500]}{hint}")

    body = resp.json()
    candidates = body.get("candidates") or []
    if not candidates:
        raise LLMCallError(f"Gemini returned no candidates: {str(body)[:400]}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    raw_text = "".join(str(p.get("text", "")) for p in parts)
    usage = body.get("usageMetadata") or {}
    return LLMResult(
        data=_extract_json_object(raw_text),
        provider="gemini",
        model=clean_model,
        prompt_tokens=int(usage.get("promptTokenCount") or 0),
        completion_tokens=int(usage.get("candidatesTokenCount") or 0),
        latency_ms=0,
        raw_text=raw_text,
    )


def list_available_models(settings: dict[str, str]) -> list[str]:
    provider = (settings.get("llm_provider") or "gemini").strip().lower()
    api_key = (settings.get("llm_api_key") or "").strip()
    base_url = (settings.get("llm_base_url") or "").strip().rstrip("/")
    timeout = float(settings.get("llm_timeout_seconds") or 20)
    if not api_key:
        raise LLMNotConfiguredError(f"No API key configured for provider '{provider}'.")

    try:
        with httpx.Client(timeout=timeout) as client:
            if provider == "gemini":
                root = base_url or "https://generativelanguage.googleapis.com"
                resp = client.get(f"{root}/v1beta/models", headers={"x-goog-api-key": api_key})
                if resp.status_code >= 400:
                    raise LLMCallError(f"Gemini HTTP {resp.status_code}: {resp.text[:400]}")
                models = resp.json().get("models") or []
                return sorted(
                    m["name"].removeprefix("models/")
                    for m in models
                    if "generateContent" in (m.get("supportedGenerationMethods") or [])
                )
            if provider in ("openai", "openai_compatible"):
                root = base_url or "https://api.openai.com/v1"
                resp = client.get(f"{root}/models", headers={"Authorization": f"Bearer {api_key}"})
                if resp.status_code >= 400:
                    raise LLMCallError(f"{provider} HTTP {resp.status_code}: {resp.text[:400]}")
                return sorted(m["id"] for m in (resp.json().get("data") or []) if m.get("id"))
            if provider == "anthropic":
                root = base_url or "https://api.anthropic.com"
                resp = client.get(
                    f"{root}/v1/models",
                    headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                )
                if resp.status_code >= 400:
                    raise LLMCallError(f"Anthropic HTTP {resp.status_code}: {resp.text[:400]}")
                return sorted(m["id"] for m in (resp.json().get("data") or []) if m.get("id"))
    except httpx.HTTPError as exc:
        raise LLMCallError(f"Failed to list models: {exc}") from exc
    return []


def _call_openai(
    provider: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    timeout: float,
    base_url: str,
) -> LLMResult:
    root = base_url or "https://api.openai.com/v1"
    url = f"{root}/chat/completions"
    payload = {
        "model": model,
        "temperature": temperature,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise LLMCallError(f"{provider} request failed: {exc}") from exc

    if resp.status_code >= 400:
        raise LLMCallError(f"{provider} HTTP {resp.status_code}: {resp.text[:500]}")

    body = resp.json()
    choices = body.get("choices") or []
    if not choices:
        raise LLMCallError(f"{provider} returned no choices: {str(body)[:400]}")
    raw_text = str((choices[0].get("message") or {}).get("content") or "")
    usage = body.get("usage") or {}
    return LLMResult(
        data=_extract_json_object(raw_text),
        provider=provider,
        model=model,
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        latency_ms=0,
        raw_text=raw_text,
    )


def _call_anthropic(
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    timeout: float,
    base_url: str,
) -> LLMResult:
    root = base_url or "https://api.anthropic.com"
    url = f"{root}/v1/messages"
    payload = {
        "model": model,
        "max_tokens": 1600,
        "temperature": temperature,
        "system": system_prompt + "\nRespond with a single valid JSON object only, no markdown fences.",
        "messages": [{"role": "user", "content": user_prompt}],
    }
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise LLMCallError(f"Anthropic request failed: {exc}") from exc

    if resp.status_code >= 400:
        raise LLMCallError(f"Anthropic HTTP {resp.status_code}: {resp.text[:500]}")

    body = resp.json()
    blocks = body.get("content") or []
    raw_text = "".join(str(b.get("text", "")) for b in blocks if b.get("type") == "text")
    usage = body.get("usage") or {}
    return LLMResult(
        data=_extract_json_object(raw_text),
        provider="anthropic",
        model=model,
        prompt_tokens=int(usage.get("input_tokens") or 0),
        completion_tokens=int(usage.get("output_tokens") or 0),
        latency_ms=0,
        raw_text=raw_text,
    )
