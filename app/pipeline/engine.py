from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from app.db import append_audit_log, get_runtime_settings
from app.llm import LLMCallError, LLMNotConfiguredError
from app.models import ApprovalDecisionRequest, RerunRequest, TriageSubmitRequest
from app.pipeline import stages
from app.security import new_id, sha256_hex, utc_now_iso


def serialize_triage_item(row: sqlite3.Row, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    d = dict(row)
    for col, key in [
        ("raw_input_json", "raw_input"),
        ("clean_output_json", "clean_output"),
        ("plan_output_json", "plan_output"),
        ("context_output_json", "context_output"),
        ("decide_output_json", "decide_output"),
        ("approval_output_json", "approval_output"),
        ("act_output_json", "act_output"),
        ("stage_timings_json", "stage_timings"),
    ]:
        raw = d.pop(col, None)
        d[key] = json.loads(raw) if raw else ({} if key == "stage_timings" else None)

    if conn is not None:
        approvals = conn.execute(
            "SELECT * FROM triage_approvals WHERE item_id = ? ORDER BY created_at DESC",
            (d["id"],),
        ).fetchall()
        d["approvals"] = [
            {
                **dict(a),
                "proposed_action": json.loads(a["proposed_action_json"]),
                "reasons": json.loads(a["reasons_json"] or "[]"),
                "final_action": json.loads(a["final_action_json"]) if a["final_action_json"] else None,
            }
            for a in approvals
        ]
        for a in d["approvals"]:
            a.pop("proposed_action_json", None)
            a.pop("reasons_json", None)
            a.pop("final_action_json", None)

        audit_rows = conn.execute(
            "SELECT seq, id, stage, event_type, actor, payload_json, prev_hash, entry_hash, created_at "
            "FROM audit_logs WHERE item_id = ? ORDER BY seq ASC",
            (d["id"],),
        ).fetchall()
        d["audit_trail"] = [
            {**dict(ar), "payload": json.loads(ar["payload_json"] or "{}")}
            for ar in audit_rows
        ]
        for ar in d["audit_trail"]:
            ar.pop("payload_json", None)
    return d


def _record_timing(timings: dict[str, int], stage: str, start_perf: float) -> dict[str, int]:
    timings[stage] = int((time.perf_counter() - start_perf) * 1000)
    return timings


def submit_and_run(conn: sqlite3.Connection, req: TriageSubmitRequest, *, actor: str = "operator") -> dict[str, Any]:
    domain = stages.load_domain(conn, req.domain_id)
    item_id = new_id("tr")
    now = utc_now_iso()
    raw_input = req.model_dump()
    raw_hash = sha256_hex(json.dumps(raw_input, sort_keys=True, default=str))
    timings: dict[str, int] = {}

    # Stage 1: INPUT
    t0 = time.perf_counter()
    conn.execute(
        """
        INSERT INTO triage_items
        (id, domain_id, source, subject, sender_email, customer_id, transaction_id, status, current_stage,
         raw_input_json, stage_timings_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'running', 'input', ?, '{}', ?, ?)
        """,
        (
            item_id,
            domain["id"],
            req.source,
            req.subject,
            req.sender_email,
            req.customer_id,
            req.transaction_id,
            json.dumps(raw_input, ensure_ascii=False),
            now,
            now,
        ),
    )
    _record_timing(timings, "input", t0)
    append_audit_log(
        conn,
        item_id=item_id,
        stage="input",
        event_type="triage.input_received",
        actor=actor,
        payload={"domain_id": domain["id"], "source": req.source, "subject": req.subject, "raw_sha256": raw_hash},
    )

    # Stage 2: CLEAN
    t0 = time.perf_counter()
    clean_output = stages.run_stage_clean(raw_input)
    _record_timing(timings, "clean", t0)
    conn.execute(
        """
        UPDATE triage_items
        SET clean_output_json = ?, content_fingerprint = ?, current_stage = 'clean',
            stage_timings_json = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            json.dumps(clean_output, ensure_ascii=False),
            clean_output["content_fingerprint"],
            json.dumps(timings),
            utc_now_iso(),
            item_id,
        ),
    )
    append_audit_log(
        conn,
        item_id=item_id,
        stage="clean",
        event_type="triage.cleaned",
        actor="system",
        payload={
            "redaction_count": clean_output["redaction_count"],
            "entities": clean_output["entities"],
            "content_fingerprint": clean_output["content_fingerprint"],
        },
    )

    return _run_from_plan(conn, item_id=item_id, domain=domain, raw_input=raw_input, clean_output=clean_output, timings=timings, guidance="")


def _run_from_plan(
    conn: sqlite3.Connection,
    *,
    item_id: str,
    domain: dict[str, Any],
    raw_input: dict[str, Any],
    clean_output: dict[str, Any],
    timings: dict[str, int],
    guidance: str,
) -> dict[str, Any]:
    settings = get_runtime_settings(conn)
    rules = stages.load_domain_rules(conn, domain["id"])
    tokens_total = int(conn.execute("SELECT llm_tokens_total FROM triage_items WHERE id = ?", (item_id,)).fetchone()["llm_tokens_total"])

    # Stage 3: PLAN (AI-first)
    t0 = time.perf_counter()
    try:
        plan_output, plan_meta = stages.run_stage_plan(
            domain=domain,
            raw_input=raw_input,
            clean_output=clean_output,
            settings=settings,
            guidance=guidance,
        )
    except (LLMNotConfiguredError, LLMCallError) as exc:
        _record_timing(timings, "plan", t0)
        status = "llm_not_configured" if isinstance(exc, LLMNotConfiguredError) else "error"
        conn.execute(
            """
            UPDATE triage_items
            SET status = ?, current_stage = 'plan', error_message = ?, stage_timings_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, str(exc), json.dumps(timings), utc_now_iso(), item_id),
        )
        append_audit_log(
            conn,
            item_id=item_id,
            stage="plan",
            event_type=f"triage.{status}",
            actor="llm",
            payload={"error": str(exc), "provider": settings.get("llm_provider")},
        )
        row = conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone()
        return serialize_triage_item(row, conn)

    _record_timing(timings, "plan", t0)
    tokens_total += int(plan_meta["prompt_tokens"]) + int(plan_meta["completion_tokens"])
    conn.execute(
        """
        UPDATE triage_items
        SET plan_output_json = ?, current_stage = 'plan', llm_tokens_total = ?,
            error_message = NULL, stage_timings_json = ?, updated_at = ?
        WHERE id = ?
        """,
        (json.dumps(plan_output, ensure_ascii=False), tokens_total, json.dumps(timings), utc_now_iso(), item_id),
    )
    append_audit_log(
        conn,
        item_id=item_id,
        stage="plan",
        event_type="triage.planned",
        actor=f"llm:{plan_meta['provider']}:{plan_meta['model']}",
        payload={
            "suspected_category": plan_output["suspected_category"],
            "steps_count": len(plan_output["steps"]),
            "lookups_count": len(plan_output["context_lookups"]),
            "tokens": plan_meta["prompt_tokens"] + plan_meta["completion_tokens"],
        },
    )

    # Stage 4: CHECK CONTEXT
    t0 = time.perf_counter()
    context_output = stages.run_stage_check_context(
        conn,
        item_id=item_id,
        domain=domain,
        raw_input=raw_input,
        clean_output=clean_output,
        plan_output=plan_output,
        rules=rules,
    )
    _record_timing(timings, "context", t0)
    conn.execute(
        """
        UPDATE triage_items
        SET context_output_json = ?, current_stage = 'context', stage_timings_json = ?, updated_at = ?
        WHERE id = ?
        """,
        (json.dumps(context_output, ensure_ascii=False, default=str), json.dumps(timings), utc_now_iso(), item_id),
    )
    append_audit_log(
        conn,
        item_id=item_id,
        stage="context",
        event_type="triage.context_checked",
        actor="system",
        payload={"metrics": context_output["metrics"], "lookups": len(context_output["executed_lookups"])},
    )

    return _run_from_decide(
        conn,
        item_id=item_id,
        domain=domain,
        raw_input=raw_input,
        clean_output=clean_output,
        plan_output=plan_output,
        context_output=context_output,
        timings=timings,
        guidance=guidance,
    )


def _run_from_decide(
    conn: sqlite3.Connection,
    *,
    item_id: str,
    domain: dict[str, Any],
    raw_input: dict[str, Any],
    clean_output: dict[str, Any],
    plan_output: dict[str, Any],
    context_output: dict[str, Any],
    timings: dict[str, int],
    guidance: str,
) -> dict[str, Any]:
    settings = get_runtime_settings(conn)
    rules = stages.load_domain_rules(conn, domain["id"])
    tokens_total = int(conn.execute("SELECT llm_tokens_total FROM triage_items WHERE id = ?", (item_id,)).fetchone()["llm_tokens_total"])

    # Stage 5: DECIDE (AI-first + deterministic guardrail overlay)
    t0 = time.perf_counter()
    try:
        decide_output, dec_meta = stages.run_stage_decide(
            domain=domain,
            raw_input=raw_input,
            clean_output=clean_output,
            plan_output=plan_output,
            context_output=context_output,
            rules=rules,
            settings=settings,
            guidance=guidance,
        )
    except (LLMNotConfiguredError, LLMCallError) as exc:
        _record_timing(timings, "decide", t0)
        status = "llm_not_configured" if isinstance(exc, LLMNotConfiguredError) else "error"
        conn.execute(
            """
            UPDATE triage_items
            SET status = ?, current_stage = 'decide', error_message = ?, stage_timings_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, str(exc), json.dumps(timings), utc_now_iso(), item_id),
        )
        append_audit_log(
            conn,
            item_id=item_id,
            stage="decide",
            event_type=f"triage.{status}",
            actor="llm",
            payload={"error": str(exc)},
        )
        row = conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone()
        return serialize_triage_item(row, conn)

    _record_timing(timings, "decide", t0)
    tokens_total += int(dec_meta["prompt_tokens"]) + int(dec_meta["completion_tokens"])
    conn.execute(
        """
        UPDATE triage_items
        SET decide_output_json = ?, current_stage = 'decide', priority = ?, category = ?,
            risk_score = ?, confidence = ?, llm_tokens_total = ?, error_message = NULL,
            stage_timings_json = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            json.dumps(decide_output, ensure_ascii=False),
            decide_output["priority"],
            decide_output["category"],
            int(decide_output["risk_score"]),
            float(decide_output["confidence"]),
            tokens_total,
            json.dumps(timings),
            utc_now_iso(),
            item_id,
        ),
    )
    append_audit_log(
        conn,
        item_id=item_id,
        stage="decide",
        event_type="triage.decided",
        actor=f"llm:{dec_meta['provider']}:{dec_meta['model']}",
        payload={
            "category": decide_output["category"],
            "priority": decide_output["priority"],
            "risk_score": decide_output["risk_score"],
            "confidence": decide_output["confidence"],
            "recommended_action": decide_output["recommended_action"],
            "approval_required": decide_output["approval_required"],
            "approval_reasons": decide_output["approval_reasons"],
            "matched_rules": [r["name"] for r in decide_output["matched_rules"]],
        },
    )

    # Stage 6: HUMAN APPROVAL GATE
    if decide_output["approval_required"]:
        approval_id = new_id("apr")
        now = utc_now_iso()
        # Supersede any stale pending approval records
        conn.execute(
            "UPDATE triage_approvals SET status = 'superseded' WHERE item_id = ? AND status = 'pending'",
            (item_id,),
        )
        conn.execute(
            """
            INSERT INTO triage_approvals (id, item_id, status, proposed_action_json, reasons_json, created_at)
            VALUES (?, ?, 'pending', ?, ?, ?)
            """,
            (
                approval_id,
                item_id,
                json.dumps(decide_output["recommended_action"], ensure_ascii=False),
                json.dumps(decide_output["approval_reasons"], ensure_ascii=False),
                now,
            ),
        )
        approval_obj = {
            "approval_id": approval_id,
            "status": "pending",
            "reasons": decide_output["approval_reasons"],
            "requested_at": now,
        }
        conn.execute(
            """
            UPDATE triage_items
            SET status = 'awaiting_approval', current_stage = 'approval',
                approval_output_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (json.dumps(approval_obj), now, item_id),
        )
        append_audit_log(
            conn,
            item_id=item_id,
            stage="approval",
            event_type="triage.approval_requested",
            actor="policy_engine",
            payload=approval_obj,
        )
        row = conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone()
        return serialize_triage_item(row, conn)

    # Auto-approve path (explicitly permitted by domain policy)
    approval_obj = {
        "approval_id": None,
        "status": "auto_approved",
        "reviewer": "policy_engine",
        "note": "Passed domain confidence, risk, and action policy thresholds.",
        "decided_at": utc_now_iso(),
        "final_action": decide_output["recommended_action"],
    }
    conn.execute(
        "UPDATE triage_items SET approval_output_json = ?, current_stage = 'approval', updated_at = ? WHERE id = ?",
        (json.dumps(approval_obj), utc_now_iso(), item_id),
    )
    append_audit_log(
        conn,
        item_id=item_id,
        stage="approval",
        event_type="triage.auto_approved",
        actor="policy_engine",
        payload=approval_obj,
    )
    return _execute_act_and_log(
        conn,
        item_id=item_id,
        domain=domain,
        raw_input=raw_input,
        decide_output=decide_output,
        final_action=decide_output["recommended_action"],
        timings=timings,
        actor="agent:auto_approved",
    )


def apply_human_approval(conn: sqlite3.Connection, item_id: str, req: ApprovalDecisionRequest) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone()
    if not row:
        raise ValueError(f"Triage item '{item_id}' not found")
    if row["status"] != "awaiting_approval":
        raise ValueError(f"Item '{item_id}' is in status '{row['status']}', not 'awaiting_approval'")

    domain = stages.load_domain(conn, row["domain_id"])
    raw_input = json.loads(row["raw_input_json"])
    decide_output = json.loads(row["decide_output_json"])
    timings = json.loads(row["stage_timings_json"] or "{}")

    apr_row = conn.execute(
        "SELECT * FROM triage_approvals WHERE item_id = ? AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    proposed = decide_output["recommended_action"]
    now = utc_now_iso()

    if req.decision == "reject":
        approval_obj = {
            "approval_id": apr_row["id"] if apr_row else None,
            "status": "rejected",
            "reviewer": req.reviewer,
            "note": req.note,
            "proposed_action": proposed,
            "decided_at": now,
        }
        if apr_row:
            conn.execute(
                "UPDATE triage_approvals SET status = 'rejected', reviewer = ?, reviewer_note = ?, decided_at = ? WHERE id = ?",
                (req.reviewer, req.note, now, apr_row["id"]),
            )
        conn.execute(
            """
            UPDATE triage_items
            SET status = 'rejected', current_stage = 'log', approval_output_json = ?,
                act_output_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                json.dumps(approval_obj),
                json.dumps({"status": "skipped", "summary": "Action rejected by human reviewer.", "executed_at": now}),
                now,
                item_id,
            ),
        )
        append_audit_log(
            conn,
            item_id=item_id,
            stage="approval",
            event_type="triage.rejected",
            actor=f"human:{req.reviewer}",
            payload=approval_obj,
        )
        append_audit_log(
            conn,
            item_id=item_id,
            stage="log",
            event_type="triage.completed",
            actor="system",
            payload={"final_status": "rejected", "reviewer": req.reviewer},
        )
        return serialize_triage_item(conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone(), conn)

    if req.decision == "modify_approve":
        if req.modified_action is None:
            raise ValueError("modified_action is required when decision is 'modify_approve'")
        final_action = req.modified_action.model_dump()
        status_label = "modified_and_approved"
    else:
        final_action = proposed
        status_label = "approved"

    approval_obj = {
        "approval_id": apr_row["id"] if apr_row else None,
        "status": status_label,
        "reviewer": req.reviewer,
        "note": req.note,
        "proposed_action": proposed,
        "final_action": final_action,
        "decided_at": now,
    }
    if apr_row:
        conn.execute(
            """
            UPDATE triage_approvals
            SET status = ?, final_action_json = ?, reviewer = ?, reviewer_note = ?, decided_at = ?
            WHERE id = ?
            """,
            (status_label, json.dumps(final_action, ensure_ascii=False), req.reviewer, req.note, now, apr_row["id"]),
        )
    conn.execute(
        "UPDATE triage_items SET approval_output_json = ?, current_stage = 'approval', updated_at = ? WHERE id = ?",
        (json.dumps(approval_obj), now, item_id),
    )
    append_audit_log(
        conn,
        item_id=item_id,
        stage="approval",
        event_type=f"triage.{status_label}",
        actor=f"human:{req.reviewer}",
        payload=approval_obj,
    )
    return _execute_act_and_log(
        conn,
        item_id=item_id,
        domain=domain,
        raw_input=raw_input,
        decide_output=decide_output,
        final_action=final_action,
        timings=timings,
        actor=f"human:{req.reviewer}",
    )


def _execute_act_and_log(
    conn: sqlite3.Connection,
    *,
    item_id: str,
    domain: dict[str, Any],
    raw_input: dict[str, Any],
    decide_output: dict[str, Any],
    final_action: dict[str, Any],
    timings: dict[str, int],
    actor: str,
) -> dict[str, Any]:
    # Stage 7: ACT
    t0 = time.perf_counter()
    act_output = stages.run_stage_act(
        conn,
        item_id=item_id,
        domain=domain,
        action=final_action,
        decide_output=decide_output,
        raw_input=raw_input,
        actor=actor,
    )
    _record_timing(timings, "act", t0)
    final_status = "completed" if act_output["status"] == "succeeded" else "action_failed"
    now = utc_now_iso()
    conn.execute(
        """
        UPDATE triage_items
        SET status = ?, current_stage = 'log', act_output_json = ?, stage_timings_json = ?, updated_at = ?
        WHERE id = ?
        """,
        (final_status, json.dumps(act_output, ensure_ascii=False, default=str), json.dumps(timings), now, item_id),
    )
    append_audit_log(
        conn,
        item_id=item_id,
        stage="act",
        event_type=f"triage.action_{act_output['status']}",
        actor=actor,
        payload={"action_type": act_output["action_type"], "summary": act_output["summary"]},
    )
    # Stage 8: LOG (explicit completion seal in immutable hash chain)
    append_audit_log(
        conn,
        item_id=item_id,
        stage="log",
        event_type="triage.completed",
        actor="system",
        payload={
            "final_status": final_status,
            "action_type": act_output["action_type"],
            "stage_timings_ms": timings,
        },
    )
    return serialize_triage_item(conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone(), conn)


def rerun_item(conn: sqlite3.Connection, item_id: str, req: RerunRequest) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM triage_items WHERE id = ?", (item_id,)).fetchone()
    if not row:
        raise ValueError(f"Triage item '{item_id}' not found")
    domain = stages.load_domain(conn, row["domain_id"])
    raw_input = json.loads(row["raw_input_json"])
    clean_output = json.loads(row["clean_output_json"]) if row["clean_output_json"] else stages.run_stage_clean(raw_input)
    timings = json.loads(row["stage_timings_json"] or "{}")

    append_audit_log(
        conn,
        item_id=item_id,
        stage=req.from_stage,
        event_type="triage.rerun_requested",
        actor="operator",
        payload={"from_stage": req.from_stage, "guidance": req.guidance},
    )
    if req.from_stage == "decide" and row["plan_output_json"] and row["context_output_json"]:
        return _run_from_decide(
            conn,
            item_id=item_id,
            domain=domain,
            raw_input=raw_input,
            clean_output=clean_output,
            plan_output=json.loads(row["plan_output_json"]),
            context_output=json.loads(row["context_output_json"]),
            timings=timings,
            guidance=req.guidance,
        )
    return _run_from_plan(
        conn,
        item_id=item_id,
        domain=domain,
        raw_input=raw_input,
        clean_output=clean_output,
        timings=timings,
        guidance=req.guidance,
    )
