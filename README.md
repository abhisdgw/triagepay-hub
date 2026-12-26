# TriagePay Hub

A full-stack **AI-first Automation Triage Agent**, **Public SaaS Website & Storefront**, and **Built-In Sandbox Payment Gateway** (FastAPI + SQLite, zero frontend build step).

## Routes

| Route | Purpose |
| --- | --- |
| `/` | Public product website, interactive 8-stage showcase, multi-currency pricing & cart, order receipt lookup, and support dispute portal |
| `/checkout/{session_id}` | Hosted sandbox checkout (Cards, UPI, NetBanking, Wallet, 3DS OTP `123456`) |
| `/dashboard` | Admin & Ops Console (8-stage inspector, Approval Queue, Domains/Rules/KB, Gateway, Double-Entry Ledger, Webhooks & HMAC, Audit Chain, AI Settings) |
| `/docs` | OpenAPI / Swagger interactive API documentation |

## Triage Pipeline

```
Input → Clean (PII redact + entities) → Plan (AI) → Check Context (Gateway + KB + Rules)
      → Decide (AI + deterministic policy) → Human Approval → Act (Idempotent) → Log (SHA-256 chain)
```

## Quick Start (Local)

```powershell
Copy-Item .env.example .env
# Optional: set LLM_PROVIDER and LLM_API_KEY in .env (or configure live under /dashboard → Settings)
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python run.py
```

Open http://127.0.0.1:8000 (website) or http://127.0.0.1:8000/dashboard (admin console).

## Run Tests

```powershell
.venv\Scripts\pytest -v
```

## Deploy to GitHub

1. Push this repository to GitHub on branch `main`.
2. **GitHub Actions CI** (`.github/workflows/ci.yml`) runs `pytest -v` on every push and pull request.
3. **GitHub Pages** (`.github/workflows/pages.yml`) automatically publishes the interactive static preview (`pages_dist/`) to `https://<username>.github.io/<repo>/` (enable *Settings → Pages → Source: GitHub Actions*).
4. **Live Full-Stack Backend**: GitHub Pages serves static files only. Deploy the FastAPI + SQLite backend with one click using the included `Dockerfile` or `render.yaml` (Render, Railway, Fly.io, or Cloud Run) and set `LLM_API_KEY` as a secret environment variable.
