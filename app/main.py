"""HTTP API. Triggers only enqueue; execution happens on the worker."""

import copy
import hmac
import json
import logging
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, select, text, update

from app import config
from app.catalog import ValidationError, check_shape, load_catalog, validate_definition
from app.db import SessionLocal, init_db, session_scope
from app.engine import enqueue
from app.models import (RUN_STATUSES, TERMINAL_RUN_STATUSES, Approval, Job, Run, Step, Workflow, iso,
                        new_id, utcnow)
from app.seed import load_seeds

log = logging.getLogger("relay.api")
STATIC = Path(__file__).parent / "static"


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str, details=None):
        self.status, self.message, self.code, self.details = status, message, code, details


def create_app(session_factory=None, seed: bool = True) -> FastAPI:
    sf = session_factory or SessionLocal
    app = FastAPI(title="Relay", version="1.0.0", description="AI workflow orchestrator")

    @app.on_event("startup")
    def _startup():
        if session_factory is None:
            init_db()
        if seed:
            load_seeds(sf)

    @app.exception_handler(ApiError)
    def _api_error(_req, exc: ApiError):
        body = {"error": {"message": exc.message, "code": exc.code}}
        if exc.details:
            body["error"]["details"] = exc.details
        return JSONResponse(status_code=exc.status, content=body)

    @app.exception_handler(RequestValidationError)
    def _validation(_req, exc: RequestValidationError):
        return JSONResponse(status_code=400, content={"error": {"message": "Invalid request", "code": "invalid_request",
                                                                "details": json.loads(json.dumps(exc.errors(), default=str))}})

    def auth(request: Request):
        header = request.headers.get("Authorization", "")
        token = header[7:] if header.startswith("Bearer ") else ""
        if not token or not hmac.compare_digest(token, config.API_TOKEN):
            raise ApiError(401, "Missing or invalid platform token (Authorization: Bearer <token>)", "unauthorized")

    async def json_body(request: Request, required=True):
        raw = await request.body()
        if not raw.strip():
            if required:
                raise ApiError(400, "Request body must be a JSON object", "invalid_json")
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise ApiError(400, "Request body is not valid JSON", "invalid_json")
        if not isinstance(data, dict):
            raise ApiError(400, "Request body must be a JSON object", "invalid_json")
        return data

    # ------------------------------------------------------------- public
    @app.get("/health")
    def health():
        with session_scope(sf) as s:
            s.execute(text("SELECT 1"))
            queued = s.scalar(select(func.count()).select_from(Job))
        return {"status": "ok", "database": "ok", "queue_depth": queued}

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/console")

    @app.get("/console", include_in_schema=False)
    def console():
        return FileResponse(STATIC / "console.html")

    # ---------------------------------------------------------- workflows
    @app.get("/catalog", dependencies=[Depends(auth)])
    def catalog():
        c = load_catalog()
        return {"nodes": list(c["nodes"].values()), "triggers": list(c["triggers"].values())}

    @app.get("/workflows", dependencies=[Depends(auth)])
    def list_workflows():
        with session_scope(sf) as s:
            rows = s.scalars(select(Workflow).order_by(Workflow.created_at)).all()
            counts = dict(s.execute(select(Run.workflow_id, func.count()).group_by(Run.workflow_id)).all())
            return [{**workflow_summary(w), "run_count": counts.get(w.id, 0)} for w in rows]

    @app.post("/workflows", dependencies=[Depends(auth)], status_code=201)
    async def create_workflow(request: Request):
        defn = await json_body(request)
        try:
            check_shape(defn)
        except ValidationError as e:
            raise ApiError(422, e.message, e.code, e.details)
        with session_scope(sf) as s:
            if s.get(Workflow, defn["id"]) is not None:
                raise ApiError(409, f"Workflow '{defn['id']}' already exists; use PUT to update it", "workflow_exists")
            now = utcnow()
            w = Workflow(id=defn["id"], name=defn.get("name", ""), description=defn.get("description", ""),
                         status="draft", definition=defn, version=0, created_at=now, updated_at=now)
            s.add(w)
            s.flush()
            return workflow_detail(w)

    @app.get("/workflows/{workflow_id}", dependencies=[Depends(auth)])
    def get_workflow(workflow_id: str):
        with session_scope(sf) as s:
            return workflow_detail(_workflow(s, workflow_id))

    @app.put("/workflows/{workflow_id}", dependencies=[Depends(auth)])
    async def update_workflow(workflow_id: str, request: Request):
        """Replace the definition. Editing a published workflow returns it to
        draft (republish to run it); in-flight runs keep their snapshot."""
        defn = await json_body(request)
        defn.setdefault("id", workflow_id)
        try:
            check_shape(defn)
        except ValidationError as e:
            raise ApiError(422, e.message, e.code, e.details)
        if defn["id"] != workflow_id:
            raise ApiError(422, "Definition id must match the URL", "id_mismatch")
        with session_scope(sf) as s:
            w = _workflow(s, workflow_id)
            w.definition, w.name, w.description = defn, defn.get("name", w.name), defn.get("description", w.description)
            w.status, w.updated_at = "draft", utcnow()
            return workflow_detail(w)

    @app.post("/workflows/{workflow_id}/publish", dependencies=[Depends(auth)])
    def publish(workflow_id: str):
        with session_scope(sf) as s:
            w = _workflow(s, workflow_id)
            try:
                warnings = validate_definition(w.definition)
            except ValidationError as e:
                raise ApiError(422, e.message, e.code, e.details)
            w.status, w.version, w.published_at, w.updated_at = "published", w.version + 1, utcnow(), utcnow()
            return {**workflow_detail(w), "warnings": warnings}

    @app.post("/workflows/{workflow_id}/trigger", dependencies=[Depends(auth)], status_code=202)
    async def manual_trigger(workflow_id: str, request: Request):
        body = await json_body(request, required=False)
        payload = body.get("input", {})
        if not isinstance(payload, dict):
            raise ApiError(400, "'input' must be a JSON object", "invalid_input")
        return _start_run(workflow_id, payload, "manual")

    @app.post("/hooks/{workflow_id}", status_code=202)
    async def webhook(workflow_id: str, request: Request):
        with session_scope(sf) as s:
            w = s.get(Workflow, workflow_id)
            trigger = (w.definition.get("trigger") or {}) if w else {}
            if w is None or trigger.get("type") != "webhook":
                raise ApiError(404, f"No webhook is configured for workflow '{workflow_id}'", "not_found")
            expected = str(trigger.get("secret") or "")
        provided = request.headers.get("X-Relay-Secret", "")
        if not provided or not expected or not hmac.compare_digest(provided, expected):
            raise ApiError(401, "Missing or invalid X-Relay-Secret", "invalid_webhook_secret")
        payload = await json_body(request)
        return _start_run(workflow_id, payload, "webhook")

    def _start_run(workflow_id: str, payload: dict, trigger_type: str):
        with session_scope(sf) as s:
            w = _workflow(s, workflow_id)
            if w.status != "published":
                raise ApiError(409, f"Workflow '{workflow_id}' is a draft; publish it before triggering", "not_published")
            snapshot = copy.deepcopy(w.definition)
            run = Run(id=new_id("run"), workflow_id=w.id, workflow_version=w.version, definition_snapshot=snapshot,
                      status="queued", trigger_type=trigger_type, input=payload, current_node_id=snapshot["entry"])
            s.add(run)
            s.flush()
            enqueue(s, run.id)
            return {"run_id": run.id, "id": run.id, "status": "queued", "workflow_id": w.id}

    # ---------------------------------------------------------------- runs
    @app.get("/runs", dependencies=[Depends(auth)])
    def list_runs(workflowId: str | None = None, status: str | None = None, limit: int = 50):
        with session_scope(sf) as s:
            q = select(Run).order_by(Run.created_at.desc()).limit(max(1, min(limit, 500)))
            if workflowId:
                q = q.where(Run.workflow_id == workflowId)
            if status:
                q = q.where(Run.status == status)
            return [run_summary(r) for r in s.scalars(q)]

    @app.get("/runs/{run_id}", dependencies=[Depends(auth)])
    def get_run(run_id: str):
        with session_scope(sf) as s:
            run = _run(s, run_id)
            steps = s.scalars(select(Step).where(Step.run_id == run_id).order_by(Step.sequence)).all()
            approvals = s.scalars(select(Approval).where(Approval.run_id == run_id).order_by(Approval.created_at)).all()
            return {**run_summary(run),
                    "input": run.input,
                    "definition_snapshot": redact_definition(run.definition_snapshot),
                    "steps": [step_view(st) for st in steps],
                    "approvals": [approval_view(a) for a in approvals]}

    @app.post("/runs/{run_id}/cancel", dependencies=[Depends(auth)])
    def cancel_run(run_id: str):
        with session_scope(sf) as s:
            run = _run(s, run_id)
            if run.status in TERMINAL_RUN_STATUSES:
                raise ApiError(409, f"Run is already {run.status}", "run_terminal")
            if run.status == "running":
                # Cooperative: the worker checks between steps; the in-flight step may finish.
                run.cancel_requested = True
                return {**run_summary(run), "cancel_requested": True}
            # queued or waiting_approval: end immediately and close pending approvals
            run.status, run.ended_by, run.finished_at, run.cancel_requested = "cancelled", "cancel", utcnow(), True
            s.execute(update(Approval).where(Approval.run_id == run_id, Approval.status == "pending")
                      .values(status="cancelled", decided_by="system:cancel", decided_at=utcnow()))
            s.execute(update(Step).where(Step.run_id == run_id, Step.status == "waiting").values(status="cancelled"))
            s.query(Job).filter(Job.run_id == run_id).delete()
            return run_summary(run)

    # ----------------------------------------------------------- approvals
    @app.get("/approvals", dependencies=[Depends(auth)])
    def list_approvals(status: str | None = None, run_id: str | None = None):
        with session_scope(sf) as s:
            q = select(Approval).order_by(Approval.created_at.desc())
            if status:
                q = q.where(Approval.status == status)
            if run_id:
                q = q.where(Approval.run_id == run_id)
            rows = s.scalars(q).all()
            wf = dict(s.execute(select(Run.id, Run.workflow_id).where(Run.id.in_([a.run_id for a in rows]))).all()) if rows else {}
            return [{**approval_view(a), "workflow_id": wf.get(a.run_id)} for a in rows]

    def _decide(approval_id: str, decision: str, comment: str | None):
        with session_scope(sf) as s:
            apr = s.get(Approval, approval_id)
            if apr is None:
                raise ApiError(404, f"Approval '{approval_id}' not found", "not_found")
            # Compare-and-set so two concurrent decisions cannot both win.
            res = s.execute(update(Approval).where(Approval.id == approval_id, Approval.status == "pending")
                            .values(status=decision, decided_by="demo-approver", decided_at=utcnow(), comment=comment))
            if res.rowcount != 1:
                s.refresh(apr)
                raise ApiError(409, f"Approval is already {apr.status}", "approval_decided")
            s.refresh(apr)
            run = s.get(Run, apr.run_id)
            if decision == "approved":
                run.status = "queued"
                enqueue(s, run.id)
            else:
                s.execute(update(Step).where(Step.run_id == run.id, Step.approval_id == approval_id)
                          .values(status="rejected", finished_at=utcnow(), output={"decision": "rejected", "decided_by": "demo-approver"}))
                run.status, run.ended_by, run.finished_at = "cancelled", "approval_rejected", utcnow()
                run.error = {"code": "approval_rejected", "node_id": apr.node_id,
                             "message": f"Approval {apr.id} was rejected by {apr.decided_by}"}
                s.query(Job).filter(Job.run_id == run.id).delete()
            return {**approval_view(apr), "run_status": run.status}

    @app.post("/approvals/{approval_id}/approve", dependencies=[Depends(auth)])
    async def approve(approval_id: str, request: Request):
        body = await json_body(request, required=False)
        return _decide(approval_id, "approved", body.get("comment"))

    @app.post("/approvals/{approval_id}/reject", dependencies=[Depends(auth)])
    async def reject(approval_id: str, request: Request):
        body = await json_body(request, required=False)
        return _decide(approval_id, "rejected", body.get("comment"))

    @app.get("/stats", dependencies=[Depends(auth)])
    def stats():
        with session_scope(sf) as s:
            by_status = dict(s.execute(select(Run.status, func.count()).group_by(Run.status)).all())
            pending = s.scalar(select(func.count()).select_from(Approval).where(Approval.status == "pending"))
            tokens = s.scalar(select(func.coalesce(func.sum(Run.ai_tokens_used), 0)))
            return {"runs": {k: by_status.get(k, 0) for k in RUN_STATUSES}, "pending_approvals": pending,
                    "ai_tokens_used": tokens}

    return app


# ------------------------------------------------------------------ views
def _workflow(s, workflow_id):
    w = s.get(Workflow, workflow_id)
    if w is None:
        raise ApiError(404, f"Workflow '{workflow_id}' not found", "not_found")
    return w


def _run(s, run_id):
    r = s.get(Run, run_id)
    if r is None:
        raise ApiError(404, f"Run '{run_id}' not found", "not_found")
    return r


def redact_definition(defn: dict) -> dict:
    d = copy.deepcopy(defn)
    if isinstance(d.get("trigger"), dict) and d["trigger"].get("secret"):
        d["trigger"]["secret"] = "***redacted***"
    return d


def workflow_summary(w: Workflow) -> dict:
    d = w.definition or {}
    return {"id": w.id, "name": w.name, "description": w.description, "status": w.status, "version": w.version,
            "trigger_type": (d.get("trigger") or {}).get("type"), "node_count": len(d.get("nodes") or []),
            "created_at": iso(w.created_at), "updated_at": iso(w.updated_at), "published_at": iso(w.published_at)}


def workflow_detail(w: Workflow) -> dict:
    return {**workflow_summary(w), "definition": redact_definition(w.definition),
            "webhook_url": f"/hooks/{w.id}" if (w.definition.get("trigger") or {}).get("type") == "webhook" else None}


def run_summary(r: Run) -> dict:
    return {"run_id": r.id, "id": r.id, "workflow_id": r.workflow_id, "workflow_version": r.workflow_version,
            "status": r.status, "trigger_type": r.trigger_type, "current_node_id": r.current_node_id,
            "steps_executed": r.steps_executed, "max_steps": (r.definition_snapshot.get("limits") or {}).get("max_steps"),
            "ai_tokens_used": r.ai_tokens_used, "error": r.error, "ended_by": r.ended_by,
            "cancel_requested": r.cancel_requested, "created_at": iso(r.created_at), "started_at": iso(r.started_at),
            "finished_at": iso(r.finished_at)}


def step_view(st: Step) -> dict:
    v = {"sequence": st.sequence, "node_id": st.node_id, "type": st.node_type, "status": st.status,
         "attempt": st.attempt, "attempts": st.attempts_log or [], "input": st.resolved_input, "output": st.output,
         "error": st.error, "idempotency_key": st.idempotency_key, "started_at": iso(st.started_at),
         "finished_at": iso(st.finished_at), "duration_ms": st.duration_ms}
    if st.node_type == "ai":
        v["tokens"] = {"prompt": st.tokens_prompt, "completion": st.tokens_completion,
                       "total": (st.tokens_prompt or 0) + (st.tokens_completion or 0)}
    if st.approval_id:
        v["approval_id"] = st.approval_id
    if st.resume_at:
        v["resume_at"] = iso(st.resume_at)
    if st.meta:
        v["meta"] = st.meta
    return v


def approval_view(a: Approval) -> dict:
    return {"id": a.id, "run_id": a.run_id, "node_id": a.node_id, "message": a.message, "status": a.status,
            "decided_by": a.decided_by, "decided_at": iso(a.decided_at), "comment": a.comment,
            "created_at": iso(a.created_at)}


app = create_app()
