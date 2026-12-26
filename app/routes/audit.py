from __future__ import annotations

import csv
import io
import json
from typing import Any

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.db import get_conn
from app.security import GENESIS_HASH, compute_audit_hash

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("/logs")
def list_audit_logs(item_id: str = "", stage: str = "", limit: int = 200) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 1000))
    with get_conn() as conn:
        clauses: list[str] = []
        params: list[Any] = []
        if item_id:
            clauses.append("item_id = ?")
            params.append(item_id)
        if stage:
            clauses.append("stage = ?")
            params.append(stage)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM audit_logs {where} ORDER BY seq DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["payload"] = json.loads(d.pop("payload_json", "{}") or "{}")
            result.append(d)
        return result


@router.get("/verify")
def verify_audit_chain() -> dict[str, Any]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM audit_logs ORDER BY seq ASC").fetchall()
        expected_prev = GENESIS_HASH
        for idx, r in enumerate(rows):
            if r["prev_hash"] != expected_prev:
                return {
                    "valid": False,
                    "checked_count": idx + 1,
                    "broken_at_seq": r["seq"],
                    "broken_at_id": r["id"],
                    "reason": f"prev_hash mismatch at seq {r['seq']}",
                }
            hash_body = {
                "id": r["id"],
                "item_id": r["item_id"],
                "stage": r["stage"],
                "event_type": r["event_type"],
                "actor": r["actor"],
                "payload": json.loads(r["payload_json"]),
                "created_at": r["created_at"],
            }
            recomputed = compute_audit_hash(expected_prev, hash_body)
            if recomputed != r["entry_hash"]:
                return {
                    "valid": False,
                    "checked_count": idx + 1,
                    "broken_at_seq": r["seq"],
                    "broken_at_id": r["id"],
                    "reason": f"entry_hash mismatch at seq {r['seq']} (record content altered)",
                }
            expected_prev = r["entry_hash"]
        return {
            "valid": True,
            "checked_count": len(rows),
            "tip_hash": expected_prev,
        }


@router.get("/export.csv")
def export_audit_csv() -> StreamingResponse:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM audit_logs ORDER BY seq ASC").fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["seq", "id", "created_at", "item_id", "stage", "event_type", "actor", "prev_hash", "entry_hash", "payload_json"])
    for r in rows:
        writer.writerow([r["seq"], r["id"], r["created_at"], r["item_id"], r["stage"], r["event_type"], r["actor"], r["prev_hash"], r["entry_hash"], r["payload_json"]])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="audit_log.csv"'},
    )
