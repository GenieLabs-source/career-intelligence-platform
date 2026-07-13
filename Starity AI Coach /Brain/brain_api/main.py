from __future__ import annotations

import os
import time
import uuid

import asyncpg
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from .models import OrchestratorRequest, OrchestratorResponse, Explanation, AuditReport, TokenUsage
from .orchestrator import DecisionEngine, AgentCoordinator, ConfidenceController
from .auditor import Auditor
from .synthesis import SynthesisEngine
from .workspaces import (
    WorkspaceCreateRequest,
    WorkspaceAdvanceRequest,
    create_workspace,
    advance_workspace,
    get_workspace,
    close_workspace,
    WORKSPACE_CONFIGS,
)

app = FastAPI(
    title="Job Genie — Brain API",
    description="Cognitive substrate for candidate and recruiter intelligence. Single entry point.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # tighten in production
    allow_methods=["*"],
    allow_headers=["*"],
)

decision_engine      = DecisionEngine()
agent_coordinator    = AgentCoordinator()
confidence_controller = ConfidenceController()
auditor              = Auditor()
synthesis_engine     = SynthesisEngine()


@app.get("/health")
async def health():
    return {"status": "ok", "service": "brain_api"}


# ── Billing / Razorpay ────────────────────────────────────────────────────────
from fastapi import Request as _BReq, Header as _BHeader
from fastapi.responses import JSONResponse as _BJSON
from pydantic import BaseModel as _VBaseModel
import json as _json


@app.get("/billing/plans")
async def billing_plans():
    from .billing.store import PLANS
    from .billing.razorpay_client import configured
    return {
        "configured": configured(),
        "plans": [
            {"id": k, "name": v["name"], "tagline": v["tagline"],
             "amount_paise": v["amount_paise"], "price": f"₹{v['amount_paise']//100:,}",
             "currency": v["currency"], "period_days": v["period_days"]}
            for k, v in PLANS.items()
        ],
    }


class OrderRequest(_VBaseModel):
    user_id: str
    plan: str


@app.post("/billing/order")
async def billing_order(req: OrderRequest):
    """Create a Razorpay order for a plan (server-side)."""
    from .billing.store import PLANS
    from .billing import razorpay_client as rzp
    plan = PLANS.get(req.plan)
    if not plan:
        raise HTTPException(status_code=400, detail="unknown plan")
    if not rzp.configured():
        return _BJSON({"error": "billing_not_configured",
                       "detail": "Razorpay keys not set yet (RAZORPAY_KEY_ID/SECRET)."}, status_code=503)
    try:
        order = await rzp.create_order(
            amount_paise=plan["amount_paise"], currency=plan["currency"],
            receipt=f"{req.user_id}:{req.plan}", notes={"person_id": req.user_id, "plan": req.plan},
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"razorpay order failed: {exc}")
    return {"order_id": order["id"], "amount": order["amount"], "currency": order["currency"],
            "key_id": rzp.RAZORPAY_KEY_ID, "plan": req.plan}


class VerifyRequest(_VBaseModel):
    user_id: str
    plan: str
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@app.post("/billing/verify")
async def billing_verify(req: VerifyRequest):
    """Verify the checkout signature and activate the plan. Never trusts the client."""
    from .billing import razorpay_client as rzp
    from .billing.store import activate_plan, PLANS, get_status
    ok = rzp.verify_payment_signature(
        order_id=req.razorpay_order_id, payment_id=req.razorpay_payment_id,
        signature=req.razorpay_signature,
    )
    if not ok:
        raise HTTPException(status_code=400, detail="signature verification failed")
    plan = PLANS.get(req.plan, {})
    await activate_plan(
        person_id=req.user_id, plan=req.plan, order_id=req.razorpay_order_id,
        payment_id=req.razorpay_payment_id, amount_paise=plan.get("amount_paise", 0),
        currency=plan.get("currency", "INR"),
    )
    from .audit_log import record
    await record(person_id=req.user_id, operation="payment_verified", target_type="subscription",
                 target_id=req.plan, new_value={"order_id": req.razorpay_order_id,
                                                "amount_paise": plan.get("amount_paise", 0)})
    return {"verified": True, "status": await get_status(req.user_id)}


@app.post("/billing/webhook")
async def billing_webhook(request: _BReq, x_razorpay_signature: str = _BHeader(default="")):
    """Razorpay webhook — signature-verified source of truth for activation."""
    import asyncio as _a
    raw = await request.body()
    from .billing import razorpay_client as rzp
    if not rzp.verify_webhook_signature(body=raw, signature=x_razorpay_signature):
        raise HTTPException(status_code=400, detail="invalid webhook signature")

    async def _handle():
        try:
            from .billing.store import activate_plan, PLANS
            payload = _json.loads(raw)
            if payload.get("event") in ("payment.captured", "order.paid"):
                entity = (payload.get("payload", {}).get("payment", {}) or {}).get("entity", {})
                notes = entity.get("notes", {}) or {}
                pid, plan = notes.get("person_id"), notes.get("plan")
                if pid and plan:
                    await activate_plan(
                        person_id=pid, plan=plan, order_id=entity.get("order_id", ""),
                        payment_id=entity.get("id", ""),
                        amount_paise=entity.get("amount", PLANS.get(plan, {}).get("amount_paise", 0)),
                        currency=entity.get("currency", "INR"),
                    )
        except Exception:
            pass

    _a.create_task(_handle())
    return {"status": "ok"}


@app.get("/billing/status/{person_id}")
async def billing_status(person_id: str):
    from .billing.store import get_status
    return {"person_id": person_id, **(await get_status(person_id))}


@app.get("/billing/usage/{person_id}")
async def billing_usage(person_id: str):
    """Per-metric {used, limit} for the 'X of Y used' UI + upgrade prompts."""
    from .entitlements.usage import get_usage
    return {"person_id": person_id, **(await get_usage(person_id))}


@app.get("/billing/voice-allowance/{person_id}")
async def billing_voice_allowance(person_id: str):
    """Whether the person may start a voice call + minutes remaining this month."""
    from .entitlements.usage import voice_allowance
    return {"person_id": person_id, **(await voice_allowance(person_id))}


class VoiceUsageRequest(_VBaseModel):
    user_id: str
    minutes: float


@app.post("/billing/voice-usage")
async def billing_voice_usage(req: VoiceUsageRequest):
    """Report voice minutes consumed at the end of a call (widget calls this)."""
    from .entitlements.usage import consume_minutes, voice_allowance
    await consume_minutes(req.user_id, req.minutes)
    return {"ok": True, **(await voice_allowance(req.user_id))}


# ── Auth (Clerk-ready) ────────────────────────────────────────────────────────
@app.get("/auth/me")
async def auth_me(request: _BReq):
    """Resolve the authenticated person from the token (or dev X-Person-Id header)."""
    from .auth import current_person, AUTH_ENABLED
    pid = await current_person(request)
    return {"person_id": pid, "auth_enabled": AUTH_ENABLED}


# ── Consent (Row 10) ──────────────────────────────────────────────────────────
class ConsentRequest(_VBaseModel):
    user_id: str
    purpose: str
    granted: bool
    scope: list | None = None


@app.post("/consent")
async def consent_set(req: ConsentRequest):
    from .privacy_consent import set_consent, CONSENT_PURPOSES
    from .audit_log import record
    if req.purpose not in CONSENT_PURPOSES:
        raise HTTPException(status_code=400, detail=f"purpose must be one of {sorted(CONSENT_PURPOSES)}")
    result = await set_consent(person_id=req.user_id, purpose=req.purpose,
                               granted=req.granted, scope=req.scope)
    await record(person_id=req.user_id, operation="consent_changed",
                 target_type="consent", target_id=req.purpose,
                 new_value={"granted": req.granted})
    return result


@app.get("/consent/{person_id}")
async def consent_get(person_id: str):
    from .privacy_consent import get_consents
    return await get_consents(person_id)


# ── GDPR: delete all data for a person (Row 12) ───────────────────────────────
@app.delete("/user/{person_id}")
async def delete_user(person_id: str):
    """Cascade-delete a person's data across Postgres + R2 files + Redis. Irreversible."""
    from .privacy_consent import delete_person_data
    from .audit_log import record
    from .storage.registry import get_storage
    from .storage.documents import list_documents, get_document

    await record(person_id=person_id, operation="account_deletion_requested",
                 target_type="person", target_id=person_id)
    # Remove files from object storage first (best-effort).
    files_removed = 0
    try:
        storage = get_storage()
        if storage.configured():
            for d in await list_documents(person_id):
                doc = await get_document(d["id"])
                if doc:
                    try:
                        storage.delete(key=doc["storage_key"]); files_removed += 1
                    except Exception:
                        pass
    except Exception:
        pass
    removed = await delete_person_data(person_id)  # clears all Postgres tables incl. event_log
    return {"person_id": person_id, "postgres_rows_removed": removed, "files_removed": files_removed}


# ── Files (résumés, evidence, audio) — object storage (R2) ────────────────────
from fastapi.responses import RedirectResponse as _Redirect


class UploadUrlRequest(_VBaseModel):
    user_id: str
    kind: str                       # resume | evidence | audio
    filename: str
    content_type: str = "application/octet-stream"


@app.post("/files/upload-url")
async def files_upload_url(req: UploadUrlRequest):
    """Return a presigned URL the client uploads the file to directly (bypasses the API)."""
    from .storage.registry import get_storage
    from .storage.documents import make_key, create_document, VALID_KINDS
    if req.kind not in VALID_KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {sorted(VALID_KINDS)}")
    storage = get_storage()
    if not storage.configured():
        return _BJSON({"error": "storage_not_configured",
                       "detail": "Set R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY / R2_BUCKET."}, status_code=503)
    key = make_key(req.user_id, req.kind, req.filename)
    url = storage.presigned_put(key=key, content_type=req.content_type)
    doc_id = await create_document(person_id=req.user_id, kind=req.kind, filename=req.filename,
                                   content_type=req.content_type, storage_key=key)
    return {"document_id": doc_id, "upload_url": url, "storage_key": key, "expires_in": 900}


class ConfirmRequest(_VBaseModel):
    document_id: str
    size: int | None = None


@app.post("/files/confirm")
async def files_confirm(req: ConfirmRequest):
    """Client calls this after a successful upload; marks the file stored."""
    from .storage.documents import confirm_document
    await confirm_document(req.document_id, size=req.size)
    return {"ok": True}


@app.get("/files/{document_id}")
async def files_get(document_id: str):
    """
    Stable, permanent URL for a file. Resolves to a fresh short-lived signed URL —
    so the link is permanent but the file stays private. (Add owner auth in prod.)
    """
    from .storage.registry import get_storage
    from .storage.documents import get_document
    doc = await get_document(document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="not found")
    storage = get_storage()
    if not storage.configured():
        raise HTTPException(status_code=503, detail="storage not configured")
    return _Redirect(storage.presigned_get(key=doc["storage_key"]), status_code=302)


@app.get("/files/list/{person_id}")
async def files_list(person_id: str, kind: str | None = None):
    from .storage.documents import list_documents
    return {"person_id": person_id, "documents": await list_documents(person_id, kind)}


@app.delete("/files/{document_id}")
async def files_delete(document_id: str):
    from .storage.registry import get_storage
    from .storage.documents import delete_document
    key = await delete_document(document_id)
    if key:
        try:
            get_storage().delete(key=key)
        except Exception:
            pass
    return {"ok": True}


@app.on_event("startup")
async def _start_followup_scheduler():
    # Optional in-process follow-up loop (guarded by FOLLOWUP_SCHEDULER_ENABLED=true).
    try:
        from .coaching.scheduler import start_scheduler
        start_scheduler()
    except Exception:
        pass


# ── Low-latency voice path (mentor-only, streaming) ───────────────────────────
from fastapi.responses import StreamingResponse as _StreamingResponse
from pydantic import BaseModel as _VBaseModel


class ConverseRequest(_VBaseModel):
    user_id: str
    message: str
    conversation_history: list = []
    career_dna_summary: str = "No Career DNA available yet."
    session_id: str | None = None
    mode: str | None = None          # None/coach = coaching; "onboarding" = Career-DNA deep-dive


@app.post("/brain/converse/stream")
async def converse_stream(req: ConverseRequest):
    """
    Real-time coach turn for voice. Bypasses the auditor+synthesis pipeline (built
    for high-stakes written output) and streams the Mentor's spoken reply on a fast
    model. Emits SSE: `data: {"delta": "..."}` lines, then `data: [DONE]`.

    Cross-channel memory: recalls the person's past conversation + active plan so the
    coach answers with full context regardless of channel, and records each turn.
    """
    import asyncio as _asyncio

    from .voice_chat import stream_voice_reply
    from .coaching.memory import recall_context, write_turn

    recalled = await recall_context(req.user_id)
    grounding = req.career_dna_summary
    if recalled:
        grounding = f"{grounding}\n\n[What you already know about them]\n{recalled}"

    # Record the user's turn (best-effort, non-blocking).
    _asyncio.create_task(
        write_turn(req.user_id, role="user", text=req.message,
                   surface="voice", session_id=req.session_id)
    )

    async def _sse():
        collected: list[str] = []
        try:
            async for delta in stream_voice_reply(
                message=req.message,
                conversation_history=req.conversation_history,
                career_dna_summary=grounding,
                mode=req.mode,
            ):
                collected.append(delta)
                yield f"data: {_json.dumps({'delta': delta})}\n\n"
        except Exception as exc:  # noqa: BLE001 — never hang the voice loop
            yield f"data: {_json.dumps({'delta': ' Sorry, I lost my train of thought there.'})}\n\n"
            yield f"data: {_json.dumps({'error': str(exc)})}\n\n"
        yield "data: [DONE]\n\n"
        # Record the assistant's turn once complete.
        reply = "".join(collected).strip()
        if reply:
            _asyncio.create_task(
                write_turn(req.user_id, role="assistant", text=reply,
                           surface="voice", session_id=req.session_id)
            )

    return _StreamingResponse(_sse(), media_type="text/event-stream")


# ── Webapp coach chat (memory-aware, persistent transcript) ───────────────────
import os as _os_chat
CHAT_MODEL = _os_chat.environ.get("CHAT_MODEL", "claude-sonnet-4-6")


class ChatRequest(_VBaseModel):
    user_id: str
    message: str
    mode: str | None = None          # None/coach = coaching; "onboarding" = Career-DNA deep-dive
    session_id: str | None = None


def _quota_response(q):
    return _BJSON({"error": "quota_exceeded", "metric": q.metric, "limit": q.limit,
                   "plan": q.plan, "upgrade": True}, status_code=402)


@app.post("/brain/chat")
async def brain_chat(req: ChatRequest):
    """Text chat with the coach — full memory + Career DNA context. Persists the turn."""
    from .coaching.reply import coach_reply_text
    from .entitlements.usage import check_and_consume, QuotaExceeded
    try:
        await check_and_consume(req.user_id, "chat_daily")
    except QuotaExceeded as q:
        return _quota_response(q)
    sid = req.session_id or str(_uuid.uuid4())
    reply = await coach_reply_text(
        person_id=req.user_id, message=req.message,
        surface="onboarding" if req.mode == "onboarding" else "webapp",
        mode=req.mode,
        session_id=sid,
    )
    return {"reply": reply, "session_id": sid}


class RecordTurnRequest(_VBaseModel):
    user_id: str
    role: str          # user | assistant
    text: str
    surface: str = "voice"
    session_id: str | None = None


@app.post("/brain/record-turn")
async def brain_record_turn(req: RecordTurnRequest):
    """Record a spoken turn (from the voice widget) into the shared transcript/memory."""
    from .coaching.memory import write_turn
    await write_turn(req.user_id, role=req.role, text=req.text, surface=req.surface, session_id=req.session_id)
    return {"ok": True}


@app.get("/brain/history/{person_id}")
async def brain_history(person_id: str, session_id: str | None = None):
    """Conversation transcript, optionally filtered by session_id."""
    from .coaching.memory import get_history
    return {"person_id": person_id, "turns": await get_history(person_id, session_id=session_id)}


@app.get("/brain/sessions/{person_id}")
async def brain_sessions(person_id: str):
    """List chat sessions for a person, newest first. Returns session_id + first user message as title + timestamp."""
    from .coaching.memory import list_sessions
    return {"person_id": person_id, "sessions": await list_sessions(person_id)}


class ProfileRequest(_VBaseModel):
    user_id: str
    summary: str


@app.post("/brain/profile")
async def brain_set_profile(req: ProfileRequest):
    """Set the person's Career DNA / background summary (stand-in for the graph in the demo)."""
    from .coaching.memory import set_profile
    return {"stored": await set_profile(req.user_id, req.summary)}


@app.get("/brain/profile/{person_id}")
async def brain_get_profile(person_id: str):
    """Read the user's profile from the canonical profiles table."""
    from .coaching.db import connect
    import json as _json

    def _j(v, fallback=None):
        if fallback is None:
            fallback = {}
        if v is None:
            return fallback
        if isinstance(v, str):
            try:
                return _json.loads(v)
            except Exception:
                return fallback
        return v

    try:
        conn = await connect()
        try:
            row = await conn.fetchrow(
                "SELECT identity, career_history, skills, development_gaps, "
                "career_map, scores, behavioral, education, evidence "
                "FROM profiles WHERE person_id=$1",
                person_id,
            )
        finally:
            await conn.close()
        if row:
            identity = _j(row["identity"], {})
            career_history = _j(row["career_history"], [])
            skills = _j(row["skills"], [])
            gaps = _j(row["development_gaps"], [])
            career_map = _j(row["career_map"], {})
            scores = _j(row["scores"], {})
            behavioral = _j(row["behavioral"], {})
            education = _j(row["education"], [])
            evidence = _j(row["evidence"], {})

            parts = []
            if identity.get("name"):
                parts.append(f"{identity['name']}, {identity.get('current_title', '')} at {identity.get('current_company', '')}.")
                if identity.get("location"):
                    parts.append(f"Based in {identity['location']}.")
                if identity.get("current_salary"):
                    parts.append(f"Current: {identity['current_salary']//100000} LPA.")
                if identity.get("target_title"):
                    parts.append(f"Targeting: {identity['target_title']}.")
            for role in (career_history if isinstance(career_history, list) else []):
                end = role.get("end") or "present"
                parts.append(f"{role.get('title','')} at {role.get('company','')} ({role.get('start','')}-{end}): {role.get('impact','')}")
            if skills:
                top = sorted(skills, key=lambda s: s.get("score", 0), reverse=True)[:5]
                parts.append("Top skills: " + ", ".join(f"{s['name']} ({s['score']}%)" for s in top))
            if gaps:
                parts.append("Gaps: " + ", ".join(f"{g['area']} ({g['current_pct']}%→{g['target_pct']}%)" for g in gaps))
            if career_map.get("target_role"):
                parts.append(f"Target: {career_map['target_role']} ({career_map.get('readiness_pct','')}% ready, {career_map.get('timeline','')})")

            summary = " ".join(parts) if parts else None
            return {
                "person_id": person_id,
                "summary": summary,
                "profile": {
                    "identity": identity,
                    "career_history": career_history,
                    "skills": skills,
                    "development_gaps": gaps,
                    "career_map": career_map,
                    "scores": scores,
                    "behavioral": behavioral,
                    "education": education,
                    "evidence": evidence,
                },
            }
    except Exception:
        pass
    return {"person_id": person_id, "summary": None, "profile": None}


@app.get("/brain/followup/outbox/{person_id}")
async def brain_followup_outbox(person_id: str):
    """Recent accountability check-ins queued/sent for this person."""
    from .coaching.db import connect
    try:
        conn = await connect()
    except Exception:
        return {"person_id": person_id, "outbox": []}
    try:
        rows = await conn.fetch(
            "SELECT channel, body, status, created_at FROM followup_outbox "
            "WHERE person_id=$1 ORDER BY created_at DESC LIMIT 20",
            person_id,
        )
        return {"person_id": person_id, "outbox": [
            {"channel": r["channel"], "body": r["body"], "status": r["status"],
             "at": r["created_at"].isoformat()} for r in rows
        ]}
    finally:
        await conn.close()


# ── Coaching: action plans + follow-up (WhatsApp / webapp) ────────────────────
@app.post("/brain/plan/generate")
async def plan_generate(req: ConverseRequest):
    """Turn the conversation into a structured action plan with a timeline, and persist it."""
    from .coaching.plans import generate_plan, save_plan
    from .coaching.followup import suggest_frequency
    from .entitlements.usage import check_and_consume, QuotaExceeded
    try:
        await check_and_consume(req.user_id, "roadmaps_total")
    except QuotaExceeded as q:
        return _quota_response(q)

    plan = await generate_plan(
        person_id=req.user_id, message=req.message,
        conversation_history=req.conversation_history,
        career_dna_summary=req.career_dna_summary,
    )
    plan_id = await save_plan(req.user_id, plan, session_id=req.session_id)
    return {"plan_id": plan_id, "plan": plan,
            "suggested_followup_frequency": suggest_frequency(plan.get("horizon"))}


@app.get("/brain/plan/{person_id}")
async def plan_get(person_id: str):
    from .coaching.plans import get_active_plan
    plan = await get_active_plan(person_id)
    return {"person_id": person_id, "plan": plan}


@app.get("/brain/plans/{person_id}")
async def plans_list(person_id: str, status: str | None = None):
    """List all plans for a person, optionally filtered by status (active/completed/archived)."""
    from .coaching.plans import get_all_plans
    plans = await get_all_plans(person_id, status=status)
    return {"person_id": person_id, "plans": plans}


class PlanActionUpdate(_VBaseModel):
    action_index: int
    status: str  # pending | in_progress | done | skipped


@app.post("/brain/plan/{plan_id}/action")
async def plan_update_action(plan_id: str, req: PlanActionUpdate):
    """Update a single action point status within a plan."""
    from .coaching.plans import update_action_status
    plan = await update_action_status(plan_id, req.action_index, req.status)
    if not plan:
        raise HTTPException(404, "Plan not found")
    return {"plan_id": plan_id, "plan": plan}


@app.post("/brain/plan/{plan_id}/complete")
async def plan_complete(plan_id: str):
    """Mark a plan as completed."""
    from .coaching.plans import update_plan_status
    ok = await update_plan_status(plan_id, "completed")
    return {"plan_id": plan_id, "completed": ok}


@app.post("/brain/plan/{plan_id}/archive")
async def plan_archive(plan_id: str):
    """Archive a plan."""
    from .coaching.plans import update_plan_status
    ok = await update_plan_status(plan_id, "archived")
    return {"plan_id": plan_id, "archived": ok}


class FollowupConsentRequest(_VBaseModel):
    user_id: str
    consent: bool
    channel: str = "webapp"        # webapp | whatsapp
    frequency: str = "weekly"      # daily | every_2_days | weekly | biweekly
    whatsapp_number: str | None = None


@app.post("/brain/followup/consent")
async def followup_consent(req: FollowupConsentRequest):
    """Record the user's follow-up consent, channel and cadence. WhatsApp needs explicit consent."""
    from .coaching.followup import set_preference
    from .entitlements.usage import feature_allowed
    if req.channel == "whatsapp" and req.consent and not await feature_allowed(req.user_id, "whatsapp"):
        return _BJSON({"error": "quota_exceeded", "metric": "whatsapp", "plan": "free",
                       "upgrade": True, "detail": "WhatsApp follow-ups need Premium."}, status_code=402)
    result = await set_preference(
        person_id=req.user_id, consent=req.consent, channel=req.channel,
        frequency=req.frequency, whatsapp_number=req.whatsapp_number,
    )
    return result


@app.get("/brain/followup/options")
async def followup_options():
    from .coaching.followup import FREQUENCY_OPTIONS, VALID_CHANNELS
    return {"channels": sorted(VALID_CHANNELS), "frequencies": list(FREQUENCY_OPTIONS.keys())}


@app.get("/brain/followup/{person_id}")
async def followup_get(person_id: str):
    from .coaching.followup import get_preference
    return {"person_id": person_id, "preference": await get_preference(person_id)}


@app.post("/brain/followup/run")
async def followup_run():
    """Process due follow-ups now (also runnable on a schedule)."""
    from .coaching.scheduler import run_due_followups
    return await run_due_followups()


# ── WhatsApp inbound webhook (Meta Cloud API) ─────────────────────────────────
from fastapi import Request as _Request
from fastapi.responses import PlainTextResponse as _PlainText


@app.get("/whatsapp/webhook")
async def whatsapp_verify(request: _Request):
    """Meta webhook verification handshake."""
    params = request.query_params
    verify_token = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
    if params.get("hub.mode") == "subscribe" and params.get("hub.verify_token") == verify_token:
        return _PlainText(params.get("hub.challenge", ""))
    raise HTTPException(status_code=403, detail="verification failed")


@app.post("/whatsapp/webhook")
async def whatsapp_inbound(request: _Request):
    """
    Receive a user's WhatsApp message, answer it IN CONTEXT (full memory of past
    conversations + their plan), and reply on WhatsApp. This is the "ask a question
    on WhatsApp any time and get a full-context answer" path.
    """
    import asyncio as _asyncio

    body = await request.json()

    async def _handle():
        try:
            from .coaching.reply import coach_reply_text, person_for_whatsapp
            from .coaching.messaging.registry import get_messaging_provider

            for entry in body.get("entry", []):
                for change in entry.get("changes", []):
                    value = change.get("value", {})
                    for msg in value.get("messages", []):
                        if msg.get("type") != "text":
                            continue
                        from_number = msg.get("from", "")
                        text = msg.get("text", {}).get("body", "")
                        if not from_number or not text:
                            continue
                        person_id = await person_for_whatsapp(from_number)
                        reply = await coach_reply_text(
                            person_id=person_id, message=text, surface="whatsapp",
                        )
                        await get_messaging_provider().send(to=from_number, body=reply)
        except Exception:
            pass  # never fail the webhook — Meta retries on non-200

    # Ack immediately (Meta requires a fast 200), handle in the background.
    _asyncio.create_task(_handle())
    return {"status": "received"}


@app.post("/brain/invoke", response_model=OrchestratorResponse)
async def invoke(request: OrchestratorRequest) -> OrchestratorResponse:
    """
    The single public interface to the Brain.
    Every surface (website, Chrome Extension, WhatsApp, Recruiter SaaS) calls this.
    """
    start = time.monotonic()
    trace_id = request.trace_id or str(uuid.uuid4())

    # 1. Classify intent and select agents
    classification = await decision_engine.classify(
        request_type=request.request_type,
        payload=request.payload,
        brain=request.brain,
    )

    # 2. Set confidence threshold (high-stakes requests require stronger evidence)
    threshold = confidence_controller.get_threshold(
        request_type=request.request_type,
        requested=request.confidence_required,
    )

    # 3. Write episodic turn (pre-invoke) — fire-and-forget
    _write_episodic_turn_bg(
        session_id=request.session_id or trace_id,
        person_id=request.user_id,
        turn_type="invoke_start",
        content={"request_type": request.request_type, "payload_keys": list(request.payload.keys())},
        trace_id=trace_id,
    )

    # 4. Run the agent ensemble
    agent_output = await agent_coordinator.run(
        agents=classification["agents"],
        strategy=classification["strategy"],
        goal=_build_goal(request),
        payload={**request.payload, "brain": request.brain, "surface": request.surface},
        person_id=request.user_id,
        session_id=request.session_id,
        budget={
            "max_latency_ms": request.max_latency_ms,
            "max_cost_usd": request.max_cost_usd,
        },
    )

    # 4. Auditor checks every output before it reaches the user
    audit = await auditor.check(
        agent_output=agent_output,
        request_type=request.request_type,
        person_id=request.user_id,
    )

    if audit.verdict == "block":
        raise HTTPException(
            status_code=422,
            detail={
                "error": "output_blocked",
                "reason": audit.blocked_reason,
                "audit_trace_id": audit.audit_trace_id,
            },
        )

    # 5. Adjust confidence based on audit
    final_confidence = max(
        0.0,
        agent_output["confidence"] + audit.confidence_adjustment,
    )

    # 6. Synthesize final response with explanation
    final_result, explanation = await synthesis_engine.synthesize(
        result=agent_output["result"],
        reasoning_trace=agent_output["reasoning_trace"],
        citations=agent_output["citations"],
        audit=audit,
        request_type=request.request_type,
        surface=request.surface,
        confidence=final_confidence,
    )

    latency_ms = int((time.monotonic() - start) * 1000)

    # Write episodic turn (post-invoke) — captures outcome for future context
    _write_episodic_turn_bg(
        session_id=request.session_id or trace_id,
        person_id=request.user_id,
        turn_type="invoke_complete",
        content={
            "request_type": request.request_type,
            "confidence": final_confidence,
            "audit_verdict": audit.verdict,
            "latency_ms": latency_ms,
            "agents": agent_output.get("agents_invoked", []),
        },
        trace_id=trace_id,
    )

    tokens = agent_output.get("tokens")
    token_usage = TokenUsage(
        input=tokens.input if tokens else 0,
        output=tokens.output if tokens else 0,
    )

    return OrchestratorResponse(
        result=final_result,
        confidence=final_confidence,
        explanation=explanation,
        audit=audit,
        trace_id=trace_id,
        agents_invoked=agent_output["agents_invoked"],
        memory_reads=0,
        memory_writes=0,
        tokens_used=token_usage,
        cost_usd=agent_output["cost_usd"],
        latency_ms=latency_ms,
        warnings=agent_output.get("warnings", []),
    )


def _write_episodic_turn_bg(
    session_id: str,
    person_id: str,
    turn_type: str,
    content: dict,
    trace_id: str,
) -> None:
    """Non-blocking episodic memory write via asyncio.create_task."""
    import asyncio
    import json

    async def _write():
        try:
            dsn = (
                f"postgresql://{os.environ['POSTGRES_USER']}:{os.environ['POSTGRES_PASSWORD']}"
                f"@postgres:5432/{os.environ['POSTGRES_DB']}"
            )
            conn = await asyncpg.connect(dsn)
            try:
                await conn.execute(
                    """
                    INSERT INTO episodic_memory
                      (session_id, person_id, turn_type, content, trace_id, occurred_at)
                    VALUES ($1, $2, $3, $4, $5, now())
                    """,
                    session_id,
                    person_id,
                    turn_type,
                    json.dumps(content, default=str),
                    trace_id,
                )
            finally:
                await conn.close()
        except Exception:
            pass  # Episodic memory is best-effort — never block the invoke path

    asyncio.create_task(_write())


# ── Workspaces ────────────────────────────────────────────────────────────────

@app.get("/brain/workspaces/types")
async def list_workspace_types():
    return {
        "workspaces": [
            {"type": k, "title": v["title"], "description": v["description"], "phases": v["phases"]}
            for k, v in WORKSPACE_CONFIGS.items()
        ]
    }


@app.post("/brain/workspace/create")
async def workspace_create(req: WorkspaceCreateRequest):
    return await create_workspace(req)


@app.post("/brain/workspace/{workspace_id}/advance")
async def workspace_advance(workspace_id: str, req: WorkspaceAdvanceRequest):
    return await advance_workspace(workspace_id, req)


@app.get("/brain/workspace/{workspace_id}")
async def workspace_get(workspace_id: str):
    return await get_workspace(workspace_id)


@app.post("/brain/workspace/{workspace_id}/close")
async def workspace_close(workspace_id: str):
    return await close_workspace(workspace_id)


# ── Recruiter Portal — Job Description (JD) ──────────────────────────────────

from pydantic import BaseModel as _BaseModel
from typing import Optional as _Optional, List as _List
import uuid as _uuid
import json as _json


# ══════════════════════════════════════════════════════════════════════════════
# STEP 18 — RECRUITER BRAIN
# ══════════════════════════════════════════════════════════════════════════════

import json as _json_module

from .llm_client import get_sync_llm_client

_anthropic_client = get_sync_llm_client()


async def _run_recruiter_brain(task: str, payload: dict) -> dict:
    """Invoke Recruiter Brain via direct Claude call (not the candidate orchestrator)."""
    from .agents.recruiter_brain import build_prompt
    prompt = build_prompt(task, payload)
    try:
        msg = _anthropic_client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
        )
        text = msg.content[0].text if msg.content else "{}"
        # extract JSON from response
        import re as _re
        m = _re.search(r'\{[\s\S]*\}', text)
        if m:
            return _json_module.loads(m.group())
        return {"raw": text}
    except Exception as exc:
        return {"error": str(exc)}


class RecruiterBrainRequest(_BaseModel):
    task: str  # jd_analysis | candidate_eval | interview_questions | shortlist_rationale | offer_strategy | pipeline_insight
    payload: dict


@app.post("/recruiter/brain/invoke")
async def recruiter_brain_invoke(req: RecruiterBrainRequest):
    """Single entry point for all Recruiter Brain tasks."""
    result = await _run_recruiter_brain(req.task, req.payload)
    return {"task": req.task, "result": result}


@app.post("/recruiter/jd/{jd_id}/analyse")
async def analyse_jd(jd_id: str):
    """Analyse a stored JD and return structured intelligence."""
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, "JD not found")
    result = await _run_recruiter_brain("jd_analysis", jd)
    # cache analysis on the JD
    jd["brain_analysis"] = result
    return {"jd_id": jd_id, "analysis": result}


@app.post("/recruiter/jd/{jd_id}/candidate/{person_id}/evaluate")
async def evaluate_candidate(jd_id: str, person_id: str, candidate_dna: _Optional[str] = None):
    """Score a specific candidate against a JD using Recruiter Brain."""
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, "JD not found")
    # fetch candidate DNA narrative from career_dna_service
    import httpx as _httpx
    dna_text = candidate_dna or ""
    if not dna_text:
        try:
            async with _httpx.AsyncClient(timeout=10) as client:
                r = await client.get(f"http://career_dna_service:8001/career-dna/narrative/{person_id}")
                if r.status_code == 200:
                    dna_text = r.json().get("narrative", "")
        except Exception:
            pass
    payload = {**jd, "candidate_dna": dna_text, "person_id": person_id}
    result = await _run_recruiter_brain("candidate_eval", payload)
    return {"jd_id": jd_id, "person_id": person_id, "evaluation": result}


@app.post("/recruiter/jd/{jd_id}/interview-questions")
async def generate_interview_questions(jd_id: str, body: dict = {}):
    """Generate targeted interview questions for a role (optionally candidate-specific)."""
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, "JD not found")
    person_id = body.get("person_id")
    candidate_dna = body.get("candidate_dna", "")
    if person_id and not candidate_dna:
        import httpx as _httpx
        try:
            async with _httpx.AsyncClient(timeout=10) as client:
                r = await client.get(f"http://career_dna_service:8001/career-dna/narrative/{person_id}")
                if r.status_code == 200:
                    candidate_dna = r.json().get("narrative", "")
        except Exception:
            pass
    payload = {
        **jd,
        "candidate_dna": candidate_dna,
        "focus_areas": body.get("focus_areas", ""),
        "interview_type": body.get("interview_type", "comprehensive"),
    }
    result = await _run_recruiter_brain("interview_questions", payload)
    return {"jd_id": jd_id, "questions": result}


@app.post("/recruiter/jd/{jd_id}/shortlist-rationale")
async def shortlist_rationale(jd_id: str, body: dict = {}):
    """Generate a shortlist rationale memo for the hiring manager."""
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, "JD not found")
    # fetch shortlist from career_dna_service
    import httpx as _httpx
    candidates = body.get("candidates", [])
    if not candidates:
        try:
            async with _httpx.AsyncClient(timeout=10) as client:
                r = await client.get(f"http://career_dna_service:8001/jd/{jd_id}/shortlist")
                if r.status_code == 200:
                    candidates = r.json().get("candidates", [])
        except Exception:
            pass
    payload = {
        **jd,
        "candidates": candidates,
        "jd_summary": f"{jd.get('job_title')} at {jd.get('company_name')} — {jd.get('job_description', '')[:300]}",
    }
    result = await _run_recruiter_brain("shortlist_rationale", payload)
    return {"jd_id": jd_id, "rationale": result}


@app.post("/recruiter/jd/{jd_id}/offer-strategy")
async def offer_strategy(jd_id: str, body: dict = {}):
    """Recommend offer structure for a candidate."""
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, "JD not found")
    payload = {
        **jd,
        "comp_band": body.get("comp_band", f"{jd.get('salary_min','?')}–{jd.get('salary_max','?')} {jd.get('currency','INR')}"),
        "candidate_motivators": body.get("candidate_motivators", ""),
        "market_data": body.get("market_data", ""),
        "current_ctc": body.get("current_ctc", ""),
    }
    result = await _run_recruiter_brain("offer_strategy", payload)
    return {"jd_id": jd_id, "offer_strategy": result}


@app.get("/recruiter/company/{company_id}/pipeline-insight")
async def pipeline_insight(company_id: str):
    """Analyse the full hiring pipeline for a company."""
    import httpx as _httpx
    analytics = {}
    try:
        async with _httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"http://career_dna_service:8001/company/{company_id}/analytics")
            if r.status_code == 200:
                analytics = r.json()
    except Exception:
        pass
    payload = {
        "company_name": company_id,
        "funnel": analytics.get("funnel", []),
        "jd_summary": analytics.get("jd_summary", []),
        "velocity": analytics.get("velocity", {}),
    }
    result = await _run_recruiter_brain("pipeline_insight", payload)
    return {"company_id": company_id, "insight": result, "analytics": analytics}


class JDCreateRequest(_BaseModel):
    # Who is creating
    created_by: str = "hiring_manager"        # hiring_manager | recruiter
    created_by_id: _Optional[str] = None
    recruiter_id: _Optional[str] = None       # kept for backwards compat
    # Role
    company_name: str
    job_title: str
    department: _Optional[str] = None
    location: str = "Remote"
    employment_type: str = "Full-time"
    experience_min: _Optional[int] = None
    experience_max: _Optional[int] = None
    salary_min: _Optional[int] = None
    salary_max: _Optional[int] = None
    currency: str = "INR"
    job_description: str
    requirements: _Optional[str] = None
    nice_to_have: _Optional[str] = None
    benefits: _Optional[str] = None
    # Hiring team
    hiring_manager_name: _Optional[str] = None
    hiring_manager_title: _Optional[str] = None
    ta_lead_name: _Optional[str] = None
    ta_lead_email: _Optional[str] = None
    # Approval
    approver_name: _Optional[str] = None
    approver_title: _Optional[str] = None     # CHRO, CEO, VP HR etc.
    approver_id: _Optional[str] = None


class JDRewriteRequest(_BaseModel):
    """HM provides rough notes; Brain rewrites into a structured JD."""
    rough_description: str
    company_name: str
    job_title: _Optional[str] = None
    department: _Optional[str] = None
    location: _Optional[str] = None
    context: _Optional[str] = None            # any extra HM context


class JDApproveRequest(_BaseModel):
    approver_id: str
    approver_name: str
    notes: _Optional[str] = None


class JDRejectRequest(_BaseModel):
    approver_id: str
    approver_name: str
    reason: str
    feedback: _Optional[str] = None           # what the HM should fix


_jd_store: dict[str, dict] = {}  # In-memory until Company DNA (Neo4j) persistence layer


# ── JD Lifecycle: status flow ────────────────────────────────────────────────
# draft → pending_approval → approved → published
#                          → rejected  → (HM revises) → pending_approval


# ── Authority Hierarchy (set during onboarding, editable) ────────────────────
_hierarchy_store: dict[str, dict] = {}  # keyed by org_id or recruiter_id


class HierarchySetRequest(_BaseModel):
    org_id: str
    hiring_manager_id: str
    hiring_manager_name: str
    approver_id: str
    approver_name: str
    approver_title: str   # CHRO | CEO | VP HR | Founder etc.
    # If approver_id == hiring_manager_id → auto-approve on submit


@app.post("/recruiter/settings/hierarchy")
async def set_hierarchy(req: HierarchySetRequest):
    """Set or update authority hierarchy for an org. Called during onboarding."""
    import datetime as _dt
    auto_approve = req.approver_id == req.hiring_manager_id
    _hierarchy_store[req.org_id] = {
        "org_id": req.org_id,
        "hiring_manager_id": req.hiring_manager_id,
        "hiring_manager_name": req.hiring_manager_name,
        "approver_id": req.approver_id,
        "approver_name": req.approver_name,
        "approver_title": req.approver_title,
        "auto_approve": auto_approve,
        "updated_at": _dt.datetime.utcnow().isoformat(),
    }
    return {"org_id": req.org_id, "auto_approve": auto_approve, "saved": True}


@app.get("/recruiter/settings/hierarchy/{org_id}")
async def get_hierarchy(org_id: str):
    h = _hierarchy_store.get(org_id)
    if not h:
        raise HTTPException(404, "Hierarchy not configured")
    return h


# ── JD Discovery Session — live back-and-forth ───────────────────────────────
_discovery_sessions: dict[str, dict] = {}

_DISCOVERY_SYSTEM = """You are Recruiter Brain running a JD Discovery Session.
Your goal is to help a Hiring Manager articulate exactly what they need in a new hire,
by asking focused, intelligent questions — one or two at a time, never overwhelming them.

Discovery flow:
1. Start by confirming the role title and department
2. Ask about team context (size, structure, who reports to whom)
3. Understand the core problem this hire solves / what they'll own
4. Extract must-have skills and experience (be specific — avoid generic lists)
5. Understand the culture and work style they want
6. Salary/comp expectations
7. Timeline and urgency

Rules:
- Ask max 2 questions per turn
- Acknowledge the HM's answer warmly before asking the next question
- If an answer is vague, probe for specifics
- After ~6-8 exchanges, offer to generate the JD draft
- When generating, produce a complete structured JD (not just bullet points)

When the HM says something like "generate", "write it", "that's enough", "let's go" —
output a JSON block at the END of your response in this exact format:
<JD_READY>
{
  "job_title": "...",
  "department": "...",
  "job_description": "...",
  "requirements": "...",
  "nice_to_have": "...",
  "benefits": "...",
  "experience_min": 0,
  "experience_max": 0,
  "key_responsibilities": [],
  "success_metrics": [],
  "brain_notes": "..."
}
</JD_READY>

Otherwise respond conversationally."""


@app.post("/recruiter/jd/discovery/start")
async def discovery_start(body: dict = {}):
    """Start a new JD Discovery Session. Returns session_id + Brain's opening message."""
    import datetime as _dt
    session_id = str(_uuid.uuid4())
    company_name = body.get("company_name", "your company")
    hm_name = body.get("hm_name", "")
    role_hint = body.get("role_hint", "")

    opening = f"Hi{' '+hm_name if hm_name else ''}! I'm here to help you build a great Job Description for {company_name}. Let's make sure we capture exactly what you're looking for.\n\n"
    if role_hint:
        opening += f"I can see you're looking for a **{role_hint}**. Before I start writing, I want to make sure I get this right.\n\n"
    opening += "Let's start with the basics:\n1. What is the exact title you have in mind?\n2. Which team or department will this person sit in — and who will they report to?"

    _discovery_sessions[session_id] = {
        "session_id": session_id,
        "company_name": company_name,
        "hm_name": hm_name,
        "role_hint": role_hint,
        "messages": [{"role": "assistant", "content": opening}],
        "jd_ready": None,
        "created_at": _dt.datetime.utcnow().isoformat(),
    }
    return {"session_id": session_id, "message": opening}


@app.post("/recruiter/jd/discovery/{session_id}/message")
async def discovery_message(session_id: str, body: dict = {}):
    """Send HM message → get Brain's next question or JD draft."""
    import re as _re, datetime as _dt
    session = _discovery_sessions.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")

    user_text = body.get("message", "").strip()
    if not user_text:
        raise HTTPException(400, "message required")

    session["messages"].append({"role": "user", "content": user_text})

    # Build conversation for Claude
    system = _DISCOVERY_SYSTEM + f"\n\nCompany: {session['company_name']}\nHiring Manager: {session['hm_name'] or 'unknown'}"
    messages = session["messages"]

    try:
        resp = _anthropic_client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=1500,
            system=system,
            messages=messages,
        )
        reply = resp.content[0].text if resp.content else "I didn't catch that — could you repeat?"
    except Exception as exc:
        reply = f"(Brain error: {exc})"

    # Check if JD is ready
    jd_data = None
    jd_match = _re.search(r'<JD_READY>([\s\S]*?)</JD_READY>', reply)
    if jd_match:
        try:
            jd_data = _json_module.loads(jd_match.group(1).strip())
            session["jd_ready"] = jd_data
        except Exception:
            pass
        # Strip the JSON block from the visible reply
        reply_clean = reply[:reply.index('<JD_READY>')].strip()
        if not reply_clean:
            reply_clean = "I've gathered everything I need. Here's your JD draft — please review and edit before submitting for approval."
        reply = reply_clean

    session["messages"].append({"role": "assistant", "content": reply})
    return {
        "session_id": session_id,
        "message": reply,
        "jd_ready": jd_data is not None,
        "jd_draft": jd_data,
        "turn": len([m for m in session["messages"] if m["role"] == "user"]),
    }


@app.get("/recruiter/jd/discovery/{session_id}")
async def discovery_get(session_id: str):
    session = _discovery_sessions.get(session_id)
    if not session:
        raise HTTPException(404, "Session not found")
    return session


@app.post("/recruiter/jd/ai-rewrite")
async def ai_rewrite_jd(req: JDRewriteRequest):
    """
    Mode A: HM dumps rough description/notes.
    Brain understands the intent and rewrites into a proper structured JD.
    Returns a fully formed JD ready for HM to review, edit, and submit.
    """
    prompt = f"""You are an expert Talent Acquisition specialist and technical writer.

A Hiring Manager has provided rough notes about a role they want to fill.
Your job is to understand their intent and rewrite this into a professional,
structured, compelling Job Description that:
- Is clear and specific (not generic corporate-speak)
- Accurately reflects what the HM described
- Is attractive to the right candidates
- Separates must-haves from nice-to-haves

Company: {req.company_name}
Role hint: {req.job_title or 'extract from description'}
Department: {req.department or 'infer from description'}
Location: {req.location or 'infer or ask'}
Additional context: {req.context or 'none'}

HIRING MANAGER'S ROUGH NOTES:
---
{req.rough_description}
---

Return a JSON object with these exact fields:
{{
  "job_title": "precise job title",
  "department": "department name",
  "seniority": "junior|mid|senior|lead|director|vp",
  "job_description": "2-4 paragraphs: role overview, what they'll own, team context, impact",
  "requirements": "bullet-style list of must-have skills and experience (as a string)",
  "nice_to_have": "bullet-style list of bonus qualifications (as a string)",
  "benefits": "any benefits/perks mentioned or leave empty",
  "experience_min": <years as integer>,
  "experience_max": <years as integer>,
  "key_responsibilities": ["responsibility 1", "responsibility 2"],
  "success_metrics": ["what does success look like in 90 days", "6 months", "1 year"],
  "brain_notes": "brief note to the HM explaining what Brain inferred or assumed — flag anything unclear"
}}"""

    try:
        msg = _anthropic_client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=3000,
            messages=[{"role": "user", "content": prompt}],
        )
        text = msg.content[0].text if msg.content else "{}"
        import re as _re
        m = _re.search(r'\{[\s\S]*\}', text)
        result = _json_module.loads(m.group()) if m else {"raw": text}
        return {
            "status": "rewritten",
            "company_name": req.company_name,
            "rewritten_jd": result,
        }
    except Exception as exc:
        raise HTTPException(500, f"Brain rewrite failed: {exc}")


@app.post("/recruiter/jd/create")
async def recruiter_create_jd(req: JDCreateRequest):
    """Create a JD. Supports both HM-authored and Recruiter-authored flows."""
    import datetime as _dt
    jd_id = str(_uuid.uuid4())
    jd = {
        "jd_id": jd_id,
        "created_by": req.created_by,
        "created_by_id": req.created_by_id or req.recruiter_id or "unknown",
        "recruiter_id": req.recruiter_id,
        "company_name": req.company_name,
        "job_title": req.job_title,
        "department": req.department,
        "location": req.location,
        "employment_type": req.employment_type,
        "experience_min": req.experience_min,
        "experience_max": req.experience_max,
        "salary_min": req.salary_min,
        "salary_max": req.salary_max,
        "currency": req.currency,
        "job_description": req.job_description,
        "requirements": req.requirements,
        "nice_to_have": req.nice_to_have,
        "benefits": req.benefits,
        "hiring_team": {
            "hiring_manager_name": req.hiring_manager_name,
            "hiring_manager_title": req.hiring_manager_title,
            "ta_lead_name": req.ta_lead_name,
            "ta_lead_email": req.ta_lead_email,
        },
        "approval": {
            "approver_name": req.approver_name,
            "approver_title": req.approver_title,
            "approver_id": req.approver_id,
            "status": "pending_approval" if req.approver_name else "draft",
            "submitted_at": _dt.datetime.utcnow().isoformat() if req.approver_name else None,
            "decided_at": None,
            "notes": None,
            "feedback": None,
        },
        "status": "pending_approval" if req.approver_name else "draft",
        "created_at": _dt.datetime.utcnow().isoformat(),
        "audit_trail": [
            {"action": "created", "by": req.created_by_id or req.recruiter_id, "role": req.created_by, "at": _dt.datetime.utcnow().isoformat()}
        ],
    }
    _jd_store[jd_id] = jd
    return jd


@app.post("/recruiter/jd/{jd_id}/submit-approval")
async def submit_for_approval(jd_id: str, body: dict = {}):
    """HM submits a draft JD for approval. Status → pending_approval."""
    import datetime as _dt
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, "JD not found")
    if jd["status"] not in ("draft", "rejected"):
        raise HTTPException(400, f"Cannot submit JD with status '{jd['status']}'")
    approver_name = body.get("approver_name", jd["approval"].get("approver_name"))
    approver_id   = body.get("approver_id",   jd["approval"].get("approver_id"))
    submitted_by  = body.get("submitted_by", jd.get("created_by_id", "hm"))

    # Auto-approve if approver == submitter (hierarchy rule)
    org_id = body.get("org_id", "")
    hierarchy = _hierarchy_store.get(org_id, {})
    auto = hierarchy.get("auto_approve") or (approver_id and approver_id == submitted_by)

    new_status = "approved" if auto else "pending_approval"
    jd["status"] = new_status
    jd["approval"].update({
        "status": new_status,
        "approver_name": approver_name,
        "approver_title": body.get("approver_title", jd["approval"].get("approver_title")),
        "approver_id": approver_id,
        "submitted_at": _dt.datetime.utcnow().isoformat(),
        "decided_at": _dt.datetime.utcnow().isoformat() if auto else None,
        "notes": "Auto-approved: approver and hiring manager are the same person." if auto else None,
    })
    action = "auto_approved" if auto else "submitted_for_approval"
    jd["audit_trail"].append({"action": action, "by": submitted_by, "at": _dt.datetime.utcnow().isoformat()})
    return {"jd_id": jd_id, "status": new_status, "auto_approved": auto, "approver": approver_name}


@app.post("/recruiter/jd/{jd_id}/approve")
async def approve_jd(jd_id: str, req: JDApproveRequest):
    """Approval authority approves the JD. Status → approved."""
    import datetime as _dt
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, "JD not found")
    if jd["status"] != "pending_approval":
        raise HTTPException(400, f"JD is not pending approval (status: {jd['status']})")
    jd["status"] = "approved"
    jd["approval"]["status"] = "approved"
    jd["approval"]["decided_at"] = _dt.datetime.utcnow().isoformat()
    jd["approval"]["notes"] = req.notes
    jd["audit_trail"].append({"action": "approved", "by": req.approver_name, "approver_id": req.approver_id, "notes": req.notes, "at": _dt.datetime.utcnow().isoformat()})
    return {"jd_id": jd_id, "status": "approved", "approved_by": req.approver_name}


@app.post("/recruiter/jd/{jd_id}/reject")
async def reject_jd(jd_id: str, req: JDRejectRequest):
    """Approval authority rejects with feedback. Status → rejected (HM can revise)."""
    import datetime as _dt
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, "JD not found")
    if jd["status"] != "pending_approval":
        raise HTTPException(400, f"JD is not pending approval (status: {jd['status']})")
    jd["status"] = "rejected"
    jd["approval"]["status"] = "rejected"
    jd["approval"]["decided_at"] = _dt.datetime.utcnow().isoformat()
    jd["approval"]["notes"] = req.reason
    jd["approval"]["feedback"] = req.feedback
    jd["audit_trail"].append({"action": "rejected", "by": req.approver_name, "reason": req.reason, "feedback": req.feedback, "at": _dt.datetime.utcnow().isoformat()})
    return {"jd_id": jd_id, "status": "rejected", "rejected_by": req.approver_name, "reason": req.reason}


@app.put("/recruiter/jd/{jd_id}/update")
async def update_jd(jd_id: str, body: dict = {}):
    """HM updates a draft or rejected JD before resubmitting."""
    import datetime as _dt
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, "JD not found")
    if jd["status"] not in ("draft", "rejected"):
        raise HTTPException(400, f"Can only edit draft or rejected JDs (status: {jd['status']})")
    updatable = ["job_title","department","location","employment_type","experience_min","experience_max",
                 "salary_min","salary_max","currency","job_description","requirements","nice_to_have","benefits"]
    for k in updatable:
        if k in body:
            jd[k] = body[k]
    if "hiring_team" in body:
        jd["hiring_team"].update(body["hiring_team"])
    jd["audit_trail"].append({"action": "updated", "by": body.get("updated_by", "hm"), "at": _dt.datetime.utcnow().isoformat()})
    return {"jd_id": jd_id, "status": jd["status"], "updated": True}


@app.get("/recruiter/jd/{jd_id}")
async def recruiter_get_jd(jd_id: str):
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, f"JD {jd_id} not found")
    return jd


@app.get("/recruiter/jd/{jd_id}/hiring-team")
async def get_hiring_team(jd_id: str):
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, f"JD {jd_id} not found")
    return {"jd_id": jd_id, "company_name": jd["company_name"], "job_title": jd["job_title"], "hiring_team": jd["hiring_team"]}


@app.get("/recruiter/jds")
async def list_jds(status: _Optional[str] = None, role: _Optional[str] = None):
    """List JDs with optional status filter. role=approver returns pending_approval only."""
    jds = list(_jd_store.values())
    if role == "approver":
        jds = [j for j in jds if j["status"] == "pending_approval"]
    elif status:
        jds = [j for j in jds if j["status"] == status]
    return {"jds": jds, "count": len(jds)}


@app.put("/recruiter/jd/{jd_id}/publish")
async def publish_jd(jd_id: str):
    """Recruiter publishes an approved JD — makes it live for candidates."""
    jd = _jd_store.get(jd_id)
    if not jd:
        raise HTTPException(404, f"JD {jd_id} not found")
    if jd["status"] != "approved":
        raise HTTPException(400, f"Only approved JDs can be published (status: {jd['status']})")
    jd["status"] = "published"
    return {"jd_id": jd_id, "status": "published"}


# ── Resume Optimizer — compound endpoint (ats + bullets + verify in one call) ──

class ResumeOptimizeRequest(_BaseModel):
    person_id: str
    resume_text: str
    job_title: str
    job_description: str
    company: _Optional[str] = None
    career_dna_summary: _Optional[str] = None


@app.post("/candidate/resume/optimize")
async def resume_optimize(req: ResumeOptimizeRequest):
    """
    One-shot Resume Optimizer:
    - ATS score vs the JD
    - Bullet improvements for weakest bullets
    - Achievement verification against Career DNA
    Returns all three in parallel.
    """
    import asyncio as _asyncio

    async def _invoke(request_type: str, payload: dict) -> dict:
        orch = OrchestratorRequest(
            request_type=request_type,
            user_id=req.person_id,
            surface="web_app",
            brain="candidate",
            payload=payload,
        )
        classification = await decision_engine.classify(
            request_type=request_type, payload=payload, brain="candidate"
        )
        agent_output = await agent_coordinator.run(
            agents=classification["agents"],
            strategy=classification["strategy"],
            goal=_build_goal(orch),
            payload={**payload, "brain": "candidate", "surface": "web_app"},
            person_id=req.person_id,
            session_id=None,
            budget={},
        )
        return agent_output.get("result", {})

    base_payload = {
        "job_title": req.job_title,
        "job_description": req.job_description,
        "company": req.company or "",
        "resume_text": req.resume_text,
        "career_dna_summary": req.career_dna_summary or "",
    }

    ats_task      = _asyncio.create_task(_invoke("ats_score", base_payload))
    bullets_task  = _asyncio.create_task(_invoke("bullet_improve", {
        **base_payload,
        "bullets": [l.strip() for l in req.resume_text.split("\n") if l.strip().startswith(("•", "-", "*")) ][:10] or ["Improve resume bullets"],
        "target_role": req.job_title,
        "seniority": "senior",
    }))
    verify_task   = _asyncio.create_task(_invoke("achievement_verify", {
        **base_payload,
        "claims": [l.strip() for l in req.resume_text.split("\n") if any(c.isdigit() for c in l)][:8],
    }))

    ats_result, bullets_result, verify_result = await _asyncio.gather(
        ats_task, bullets_task, verify_task, return_exceptions=True
    )

    return {
        "person_id": req.person_id,
        "job_title": req.job_title,
        "ats_score": ats_result if not isinstance(ats_result, Exception) else {"error": str(ats_result)},
        "bullet_improvements": bullets_result if not isinstance(bullets_result, Exception) else {"error": str(bullets_result)},
        "achievement_verification": verify_result if not isinstance(verify_result, Exception) else {"error": str(verify_result)},
    }


# ── Career Intelligence — compound endpoint ────────────────────────────────────

class CareerIntelRequest(_BaseModel):
    person_id: str
    current_role: str
    target_role: _Optional[str] = None
    location: str = "India"
    career_dna_summary: _Optional[str] = None


@app.post("/candidate/career-intelligence")
async def career_intelligence(req: CareerIntelRequest):
    """
    Career Intelligence dashboard — runs in parallel:
    - Career trajectory map
    - Salary intelligence for current role
    - Alternate paths
    Returns all three results.
    """
    import asyncio as _asyncio

    async def _invoke(request_type: str, payload: dict) -> dict:
        orch = OrchestratorRequest(
            request_type=request_type,
            user_id=req.person_id,
            surface="web_app",
            brain="candidate",
            payload=payload,
        )
        classification = await decision_engine.classify(
            request_type=request_type, payload=payload, brain="candidate"
        )
        agent_output = await agent_coordinator.run(
            agents=classification["agents"],
            strategy=classification["strategy"],
            goal=_build_goal(orch),
            payload={**payload, "brain": "candidate", "surface": "web_app"},
            person_id=req.person_id,
            session_id=None,
            budget={},
        )
        return agent_output.get("result", {})

    base = {
        "current_role": req.current_role,
        "target_role": req.target_role or "",
        "location": req.location,
        "career_dna_summary": req.career_dna_summary or "",
    }

    map_task     = _asyncio.create_task(_invoke("career_map", {**base, "max_years": 5}))
    salary_task  = _asyncio.create_task(_invoke("salary_intelligence", {**base, "target_role": req.current_role}))
    pivot_task   = _asyncio.create_task(_invoke("alternate_path", base))

    map_result, salary_result, pivot_result = await _asyncio.gather(
        map_task, salary_task, pivot_task, return_exceptions=True
    )

    return {
        "person_id": req.person_id,
        "current_role": req.current_role,
        "career_map": map_result if not isinstance(map_result, Exception) else {"error": str(map_result)},
        "salary_intelligence": salary_result if not isinstance(salary_result, Exception) else {"error": str(salary_result)},
        "alternate_paths": pivot_result if not isinstance(pivot_result, Exception) else {"error": str(pivot_result)},
    }


# ── Job Discovery — per-job match score endpoint ────────────────────────────────

class JobMatchBatchRequest(_BaseModel):
    person_id: str
    career_dna_summary: str
    goals: _Optional[str] = None
    motivators: _Optional[str] = None
    work_style: _Optional[str] = None
    salary_floor: _Optional[str] = None
    jobs: _List[dict]   # list of {job_title, company, job_description, url}


@app.post("/candidate/jobs/match-batch")
async def match_jobs_batch(req: JobMatchBatchRequest):
    """
    Score a batch of discovered jobs against the candidate's Career DNA
    using the full 11-dimension match engine. Returns scores for each job.
    """
    import asyncio as _asyncio

    async def _score_one(job: dict) -> dict:
        try:
            orch = OrchestratorRequest(
                request_type="job_match",
                user_id=req.person_id,
                surface="web_app",
                brain="candidate",
                payload={
                    "job_title": job.get("job_title", ""),
                    "company": job.get("company", ""),
                    "job_description": job.get("job_description", ""),
                    "career_dna_summary": req.career_dna_summary,
                    "goals": req.goals or "",
                    "motivators": req.motivators or "",
                    "work_style": req.work_style or "",
                    "salary_floor": req.salary_floor or "",
                },
            )
            classification = await decision_engine.classify(
                request_type="job_match",
                payload=orch.payload,
                brain="candidate",
            )
            agent_output = await agent_coordinator.run(
                agents=classification["agents"],
                strategy=classification["strategy"],
                goal=_build_goal(orch),
                payload={**orch.payload, "brain": "candidate", "surface": "web_app"},
                person_id=req.person_id,
                session_id=None,
                budget={"max_latency_ms": 15000},
            )
            result = agent_output.get("result", {})
            return {
                "url": job.get("url", ""),
                "job_title": job.get("job_title", ""),
                "company": job.get("company", ""),
                "overall_score": result.get("overall_score", 0),
                "tier": result.get("tier", "Weak"),
                "top_3_reasons": result.get("top_3_reasons_to_apply", []),
                "top_3_risks": result.get("top_3_risks", []),
                "dimensions": result.get("dimensions", {}),
            }
        except Exception as exc:
            return {"url": job.get("url", ""), "error": str(exc), "overall_score": 0, "tier": "Weak"}

    # Run up to 5 in parallel to stay within rate limits
    chunk = req.jobs[:20]
    results = []
    for i in range(0, len(chunk), 5):
        batch = chunk[i:i+5]
        batch_results = await _asyncio.gather(*[_score_one(j) for j in batch])
        results.extend(batch_results)

    results.sort(key=lambda x: x.get("overall_score", 0), reverse=True)
    return {"person_id": req.person_id, "scored_jobs": results, "total": len(results)}


# ── Archetype Detection ───────────────────────────────────────────────────────
@app.get("/candidate/archetype/{person_id}")
async def get_archetype(person_id: str):
    """Run behavioral_intelligence agent to detect Career DNA Archetype."""
    try:
        orch = OrchestratorRequest(
            request_type="behavioral_profile",
            user_id=person_id,
            surface="web_app",
            brain="candidate",
            payload={"person_id": person_id, "context": "Detect archetype label"},
        )
        classification = await decision_engine.classify(
            request_type="behavioral_profile",
            payload=orch.payload,
            brain="candidate",
        )
        output = await agent_coordinator.run(
            agents=classification["agents"],
            strategy=classification["strategy"],
            goal=f"Detect Career DNA Archetype for person {person_id}",
            payload={**orch.payload, "brain": "candidate", "surface": "web_app"},
            person_id=person_id,
            session_id=None,
            budget={"max_latency_ms": 15000},
        )
        result = output.get("result", {})
        return {
            "person_id": person_id,
            "archetype": result.get("archetype", result.get("profile_type", "Builder")),
            "archetype_description": result.get("archetype_description", result.get("summary", "")),
            "dominant_traits": result.get("dominant_traits", result.get("key_traits", [])),
            "work_style_summary": result.get("work_style_summary", ""),
        }
    except Exception as exc:
        return {"person_id": person_id, "archetype": "Builder", "archetype_description": str(exc), "dominant_traits": []}


# ── Interview Focus Prediction ────────────────────────────────────────────────
class InterviewFocusRequest(_BaseModel):
    person_id: str
    job_title: str
    company: str
    job_description: _Optional[str] = None
    application_id: _Optional[str] = None


@app.post("/candidate/interview-focus")
async def interview_focus(req: InterviewFocusRequest):
    """Predict interview focus areas for a specific role using interview_prep agent."""
    orch = OrchestratorRequest(
        request_type="interview_prep",
        user_id=req.person_id,
        surface="web_app",
        brain="candidate",
        payload={
            "job_title": req.job_title,
            "company": req.company,
            "seniority": "senior",
            "context": req.job_description or f"{req.job_title} at {req.company}",
        },
    )
    classification = await decision_engine.classify(
        request_type="interview_prep",
        payload=orch.payload,
        brain="candidate",
    )
    output = await agent_coordinator.run(
        agents=classification["agents"],
        strategy=classification["strategy"],
        goal=f"Predict interview focus for {req.job_title} at {req.company}",
        payload={**orch.payload, "brain": "candidate", "surface": "web_app"},
        person_id=req.person_id,
        session_id=None,
        budget={"max_latency_ms": 20000},
    )
    result = output.get("result", {})
    return {
        "job_title": req.job_title,
        "company": req.company,
        "predicted_focus_areas": result.get("predicted_focus_areas", result.get("focus_areas", [])),
        "likely_questions": result.get("likely_questions", result.get("predicted_questions", []))[:5],
        "preparation_tips": result.get("preparation_strategy", result.get("tips", [])),
        "red_flags_to_address": result.get("red_flags", []),
    }


# ── Peer Benchmarking ─────────────────────────────────────────────────────────
class PeerBenchmarkRequest(_BaseModel):
    person_id: str
    job_title: str
    location: str = "India"
    years_experience: _Optional[int] = None


@app.post("/candidate/peer-benchmark")
async def peer_benchmark(req: PeerBenchmarkRequest):
    """Compare candidate against market peers applying to same/similar roles."""
    orch = OrchestratorRequest(
        request_type="salary_intelligence",
        user_id=req.person_id,
        surface="web_app",
        brain="candidate",
        payload={
            "target_role": req.job_title,
            "location": req.location,
            "years_experience": req.years_experience or 5,
            "context": f"Peer benchmarking for {req.job_title} in {req.location}",
            "include_peer_data": True,
        },
    )
    classification = await decision_engine.classify(
        request_type="salary_intelligence",
        payload=orch.payload,
        brain="candidate",
    )
    output = await agent_coordinator.run(
        agents=classification["agents"],
        strategy=classification["strategy"],
        goal=f"Peer benchmark for {req.job_title} candidates in {req.location}",
        payload={**orch.payload, "brain": "candidate", "surface": "web_app"},
        person_id=req.person_id,
        session_id=None,
        budget={"max_latency_ms": 20000},
    )
    result = output.get("result", {})
    return {
        "job_title": req.job_title,
        "location": req.location,
        "market_data": result.get("market_data", {}),
        "peer_comparison": result.get("peer_comparison", result.get("benchmarks", {})),
        "salary_timeline": result.get("salary_growth_timeline", result.get("growth_timeline", [])),
        "negotiation_strategy": result.get("negotiation_strategy", ""),
        "market_position": result.get("market_position", "competitive"),
    }


# ── Similar Roles ─────────────────────────────────────────────────────────────
class SimilarRolesRequest(_BaseModel):
    person_id: str
    current_role: str
    rejected_company: _Optional[str] = None
    context: _Optional[str] = None


@app.post("/candidate/similar-roles")
async def find_similar_roles(req: SimilarRolesRequest):
    """Find similar / adjacent roles the candidate should target after a rejection."""
    orch = OrchestratorRequest(
        request_type="alternate_path",
        user_id=req.person_id,
        surface="web_app",
        brain="candidate",
        payload={
            "current_role": req.current_role,
            "context": req.context or f"Find roles similar to {req.current_role}",
        },
    )
    classification = await decision_engine.classify(
        request_type="alternate_path",
        payload=orch.payload,
        brain="candidate",
    )
    output = await agent_coordinator.run(
        agents=classification["agents"],
        strategy=classification["strategy"],
        goal=f"Find similar roles to {req.current_role} after rejection",
        payload={**orch.payload, "brain": "candidate", "surface": "web_app"},
        person_id=req.person_id,
        session_id=None,
        budget={"max_latency_ms": 15000},
    )
    result = output.get("result", {})
    paths = result.get("alternate_paths", result.get("paths", []))
    return {
        "current_role": req.current_role,
        "similar_roles": [p.get("title", p.get("role", "")) for p in paths[:5] if isinstance(p, dict)],
        "adjacent_companies": result.get("target_companies", [])[:5],
        "paths": paths[:5],
    }


def _build_goal(request: OrchestratorRequest) -> str:
    type_to_goal = {
        "career_map":           f"Build a career trajectory map toward {request.payload.get('target_role', 'target role')}",
        "skill_gap":            f"Identify skill gaps for {request.payload.get('target_role', 'target role')}",
        "job_match":            f"Score match for job: {request.payload.get('job_title', 'role')}",
        "offer_evaluation":     f"Evaluate offer of {request.payload.get('offer_ctc', 'N/A')}",
        "mentor_session":       request.payload.get("message", "Continue mentor session"),
        "resume_tailor":        f"Tailor resume for: {request.payload.get('job_title', 'role')}",
        "behavioral_profile":   "Update behavioral intelligence profile",
        "retention_predict":    f"Predict retention for role: {request.payload.get('role', 'unknown')}",
        "cover_letter":         f"Write a compelling cover letter for {request.payload.get('job_title', 'the role')} at {request.payload.get('company', 'the company')}",
        "ats_score":            f"Score resume against ATS requirements for {request.payload.get('job_title', 'role')} and provide improvement actions",
        "bullet_improve":       f"Improve {len(request.payload.get('bullets', [request.payload.get('bullet', '')]))} resume bullet(s) for {request.payload.get('target_role', 'target role')} — stronger verbs, quantified outcomes, business impact",
        "interview_prep":       f"Prepare candidate for interview at {request.payload.get('company', 'target company')} for {request.payload.get('job_title', 'role')} — predictive questions, company intel, strategy",
        "salary_intelligence":  f"Provide salary intelligence and market benchmarks for {request.payload.get('target_role', 'role')} in {request.payload.get('location', 'target market')}",
        "alternate_path":       f"Identify non-linear alternate career paths from {request.payload.get('current_role', 'current role')} that the candidate may not have considered",
        "rejection_analysis":   f"Analyse rejection from {request.payload.get('company', 'company')} for {request.payload.get('job_title', 'role')} — root cause, scorecard, next steps",
        "achievement_verify":   f"Verify {len(request.payload.get('claims', []))} resume achievement claims against Career DNA evidence — badge each as Verified/Partial/Unverified",
    }
    return type_to_goal.get(request.request_type, request.request_type)
