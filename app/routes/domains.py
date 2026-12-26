from __future__ import annotations

import json
from typing import Any
from fastapi import APIRouter, HTTPException

from app.db import append_audit_log, get_conn
from app.models import (
    DomainCreateRequest,
    DomainUpdateRequest,
    KBArticleCreateRequest,
    RuleCreateRequest,
)
from app.security import new_id, utc_now_iso

router = APIRouter(prefix="/api/domains", tags=["domains"])


def _serialize_domain(conn: Any, row: Any) -> dict[str, Any]:
    did = row["id"]
    rules = [
        {
            "id": r["id"],
            "domain_id": r["domain_id"],
            "name": r["name"],
            "description": r["description"],
            "conditions": json.loads(r["conditions_json"]),
            "effect": json.loads(r["effect_json"]),
            "priority_order": r["priority_order"],
            "enabled": bool(r["enabled"]),
            "created_at": r["created_at"],
        }
        for r in conn.execute(
            "SELECT * FROM domain_rules WHERE domain_id = ? ORDER BY priority_order ASC, created_at ASC",
            (did,),
        ).fetchall()
    ]
    kb = [
        {
            "id": k["id"],
            "domain_id": k["domain_id"],
            "title": k["title"],
            "tags": json.loads(k["tags_json"] or "[]"),
            "content": k["content"],
            "created_at": k["created_at"],
        }
        for k in conn.execute("SELECT * FROM kb_articles WHERE domain_id = ? ORDER BY created_at DESC", (did,)).fetchall()
    ]
    return {
        "id": did,
        "name": row["name"],
        "description": row["description"],
        "categories": json.loads(row["categories_json"]),
        "allowed_actions": json.loads(row["allowed_actions_json"]),
        "policy": json.loads(row["policy_json"]),
        "system_instructions": row["system_instructions"],
        "enabled": bool(row["enabled"]),
        "rules": rules,
        "kb_articles": kb,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@router.get("")
def list_domains() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM domains ORDER BY created_at ASC").fetchall()
        return [_serialize_domain(conn, r) for r in rows]


@router.post("")
def create_domain(req: DomainCreateRequest) -> dict[str, Any]:
    now = utc_now_iso()
    default_policy = {
        "auto_approve_enabled": False,
        "min_auto_confidence": 0.9,
        "max_auto_risk_score": 25,
        "max_auto_refund_minor": 0,
        "require_human_for_actions": req.allowed_actions,
        "default_queue": f"{req.id}-ops",
        "sla_minutes": 120,
    }
    policy = {**default_policy, **(req.policy or {})}
    with get_conn() as conn:
        existing = conn.execute("SELECT id FROM domains WHERE id = ?", (req.id,)).fetchone()
        if existing:
            raise HTTPException(status_code=409, detail=f"Domain '{req.id}' already exists")
        conn.execute(
            """
            INSERT INTO domains
            (id, name, description, categories_json, allowed_actions_json, policy_json, system_instructions, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                req.id,
                req.name,
                req.description,
                json.dumps(req.categories),
                json.dumps(req.allowed_actions),
                json.dumps(policy),
                req.system_instructions,
                1 if req.enabled else 0,
                now,
                now,
            ),
        )
        append_audit_log(conn, stage="config", event_type="domain.created", actor="operator", payload={"domain_id": req.id})
        row = conn.execute("SELECT * FROM domains WHERE id = ?", (req.id,)).fetchone()
        return _serialize_domain(conn, row)


@router.put("/{domain_id}")
def update_domain(domain_id: str, req: DomainUpdateRequest) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Domain not found")
        name = req.name if req.name is not None else row["name"]
        desc = req.description if req.description is not None else row["description"]
        cats = req.categories if req.categories is not None else json.loads(row["categories_json"])
        acts = req.allowed_actions if req.allowed_actions is not None else json.loads(row["allowed_actions_json"])
        pol = req.policy if req.policy is not None else json.loads(row["policy_json"])
        inst = req.system_instructions if req.system_instructions is not None else row["system_instructions"]
        enabled = (1 if req.enabled else 0) if req.enabled is not None else row["enabled"]
        conn.execute(
            """
            UPDATE domains
            SET name = ?, description = ?, categories_json = ?, allowed_actions_json = ?,
                policy_json = ?, system_instructions = ?, enabled = ?, updated_at = ?
            WHERE id = ?
            """,
            (name, desc, json.dumps(cats), json.dumps(acts), json.dumps(pol), inst, enabled, utc_now_iso(), domain_id),
        )
        append_audit_log(conn, stage="config", event_type="domain.updated", actor="operator", payload={"domain_id": domain_id})
        updated = conn.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        return _serialize_domain(conn, updated)


@router.delete("/{domain_id}")
def delete_domain(domain_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM domains WHERE id = ?", (domain_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Domain not found")
        append_audit_log(conn, stage="config", event_type="domain.deleted", actor="operator", payload={"domain_id": domain_id})
        return {"deleted": True, "id": domain_id}


@router.post("/{domain_id}/rules")
def create_rule(domain_id: str, req: RuleCreateRequest) -> dict[str, Any]:
    with get_conn() as conn:
        if not conn.execute("SELECT id FROM domains WHERE id = ?", (domain_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Domain not found")
        rid = new_id("rule")
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO domain_rules
            (id, domain_id, name, description, conditions_json, effect_json, priority_order, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rid,
                domain_id,
                req.name,
                req.description,
                json.dumps(req.conditions),
                json.dumps(req.effect),
                req.priority_order,
                1 if req.enabled else 0,
                now,
            ),
        )
        append_audit_log(conn, stage="config", event_type="rule.created", actor="operator", payload={"domain_id": domain_id, "rule_id": rid})
        return {"id": rid, "domain_id": domain_id, **req.model_dump(), "created_at": now}


@router.delete("/{domain_id}/rules/{rule_id}")
def delete_rule(domain_id: str, rule_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM domain_rules WHERE id = ? AND domain_id = ?", (rule_id, domain_id))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Rule not found")
        return {"deleted": True, "id": rule_id}


@router.post("/{domain_id}/kb")
def create_kb(domain_id: str, req: KBArticleCreateRequest) -> dict[str, Any]:
    with get_conn() as conn:
        if not conn.execute("SELECT id FROM domains WHERE id = ?", (domain_id,)).fetchone():
            raise HTTPException(status_code=404, detail="Domain not found")
        kid = new_id("kb")
        now = utc_now_iso()
        conn.execute(
            "INSERT INTO kb_articles (id, domain_id, title, tags_json, content, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (kid, domain_id, req.title, json.dumps(req.tags), req.content, now),
        )
        return {"id": kid, "domain_id": domain_id, **req.model_dump(), "created_at": now}


@router.delete("/{domain_id}/kb/{kb_id}")
def delete_kb(domain_id: str, kb_id: str) -> dict[str, Any]:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM kb_articles WHERE id = ? AND domain_id = ?", (kb_id, domain_id))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="KB article not found")
        return {"deleted": True, "id": kb_id}
