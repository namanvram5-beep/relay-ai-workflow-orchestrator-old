"""The durable execution engine.

Invariants (see README "Durability design"):
  * Run state lives only in the database. The worker holds nothing that cannot
    be rebuilt from the runs/steps/approvals/jobs tables.
  * Persist, then advance: a step's completion (output, tokens, idempotency key)
    and the run's cursor move happen in ONE transaction.
  * A step row is created (status=running, steps_executed+1) BEFORE the node
    executes. If the worker dies mid-step, the resumed worker finds that row and
    re-executes the same node with the same Idempotency-Key, so the mock world
    absorbs the replay if the first attempt landed.
  * Idempotency key = "{run_id}:{node_id}:{sequence}". Stable across retries and
    resumes (no attempt number); distinct per loop iteration.
  * requires_approval nodes execute only if an approved Approval row exists for
    the run. Nothing a model outputs can write an Approval row.
"""

import logging
import random
import threading
import time
import uuid
from datetime import timedelta

import httpx
from sqlalchemy import delete, select, update

from app import config
from app.ai import PermanentError, Provider, TransientError, default_provider, run_ai_node
from app.catalog import is_side_effect, requires_approval
from app.db import SessionLocal, session_scope
from app.egress import check_egress
from app.models import TERMINAL_RUN_STATUSES, Approval, Job, Run, Step, aware, utcnow
from app.templates import TemplateError, resolve

log = logging.getLogger("relay.engine")


class LeaseLost(Exception):
    pass


def world_url(url: str) -> str:
    if url.startswith(config.SEED_WORLD_PREFIX):
        return config.MOCK_WORLD_URL + url[len(config.SEED_WORLD_PREFIX):]
    return url


def enqueue(session, run_id: str, available_at=None) -> None:
    """Create or reset the single queue job for a run (idempotent)."""
    job = session.scalar(select(Job).where(Job.run_id == run_id))
    when = available_at or utcnow()
    if job is None:
        session.add(Job(run_id=run_id, available_at=when))
    else:
        job.available_at, job.lease_owner, job.lease_expires_at, job.lease_token = when, None, None, None


class _Heartbeat:
    """Extends the job lease in the background while a run is being processed."""

    def __init__(self, engine: "Engine", run_id: str):
        self.engine, self.run_id = engine, run_id
        self.stop = threading.Event()
        self.lost = False
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        while not self.stop.wait(config.HEARTBEAT_SECONDS):
            try:
                if not self.engine.extend_lease(self.run_id):
                    self.lost = True
                    return
            except Exception:  # transient DB hiccup: try again next beat
                log.exception("heartbeat failed")

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=2)


class Engine:
    def __init__(self, session_factory=None, http_client: httpx.Client | None = None,
                 provider: Provider | None = None, worker_id: str | None = None, sleep=time.sleep):
        self.sf = session_factory or SessionLocal
        self.http = http_client or httpx.Client(timeout=config.HTTP_TIMEOUT_SECONDS)
        self.provider = provider or default_provider()
        self.worker_id = worker_id or f"worker_{uuid.uuid4().hex[:8]}"
        self.sleep = sleep
        self._hb: _Heartbeat | None = None
        self._tokens: dict[str, str] = {}  # run_id -> fencing token of our current lease

    # ------------------------------------------------------------------ queue
    def claim_job(self) -> str | None:
        """Claim one due job via compare-and-set on the lease. Portable across
        SQLite and Postgres and safe with several workers (the UPDATE's WHERE is
        re-checked under the row lock). Each claim issues a fresh fencing token."""
        now = utcnow()
        with session_scope(self.sf) as s:
            candidates = s.execute(
                select(Job.id, Job.run_id)
                .where(Job.available_at <= now)
                .where((Job.lease_expires_at.is_(None)) | (Job.lease_expires_at < now))
                .order_by(Job.available_at)
                .limit(5)
            ).all()
            for job_id, run_id in candidates:
                token = uuid.uuid4().hex
                res = s.execute(
                    update(Job)
                    .where(Job.id == job_id)
                    .where((Job.lease_expires_at.is_(None)) | (Job.lease_expires_at < now))
                    .values(lease_owner=self.worker_id, lease_token=token,
                            lease_expires_at=now + timedelta(seconds=config.LEASE_SECONDS),
                            claims=Job.claims + 1)
                )
                if res.rowcount == 1:
                    self._tokens[run_id] = token
                    return run_id
        return None

    def _fence(self, s, run_id: str) -> None:
        """Lease fencing. Must be the FIRST statement of every worker write
        transaction: renews the lease only if this worker still holds the same,
        unexpired lease (owner + token). The UPDATE takes the job row's write lock
        (Postgres row lock / SQLite write lock), so no other worker can claim the
        job between this check and our commit. Raises LeaseLost otherwise."""
        token = self._tokens.get(run_id)
        now = utcnow()
        if token is not None:
            res = s.execute(
                update(Job)
                .where(Job.run_id == run_id, Job.lease_owner == self.worker_id, Job.lease_token == token,
                       Job.lease_expires_at > now)
                .values(lease_expires_at=now + timedelta(seconds=config.LEASE_SECONDS))
            )
            if res.rowcount == 1:
                return
        raise LeaseLost(f"worker {self.worker_id} no longer holds the lease for {run_id}")

    def extend_lease(self, run_id: str) -> bool:
        try:
            with session_scope(self.sf) as s:
                self._fence(s, run_id)
            return True
        except LeaseLost:
            return False

    def run_once(self) -> bool:
        run_id = self.claim_job()
        if not run_id:
            return False
        try:
            with _Heartbeat(self, run_id) as hb:
                self._hb = hb
                self.process(run_id)
        except LeaseLost:
            log.warning("lease lost on %s; another worker will continue it", run_id)
        except Exception:
            # An unexpected engine bug outside node execution: keep the job (lease
            # will expire and it is retried) rather than silently dropping a run.
            # Node-level errors are converted into failed steps in _execute.
            log.exception("unexpected error processing %s", run_id)
        finally:
            self._hb = None
            self._tokens.pop(run_id, None)
        return True

    def run_forever(self, stop: threading.Event | None = None):
        log.info("worker %s started", self.worker_id)
        while not (stop and stop.is_set()):
            try:
                worked = self.run_once()
            except Exception:
                log.exception("worker loop error")
                worked = False
            if not worked:
                time.sleep(config.POLL_INTERVAL_SECONDS)

    def drain(self, max_iterations: int = 1000) -> None:
        """Test helper: process every due job until the queue is idle."""
        for _ in range(max_iterations):
            if not self.run_once():
                return

    # ------------------------------------------------------------- execution
    def _check_lease(self):
        if self._hb is not None and self._hb.lost:
            raise LeaseLost()

    def process(self, run_id: str) -> None:
        with session_scope(self.sf) as s:
            self._fence(s, run_id)
            run = s.get(Run, run_id)
            if run is None or run.status in TERMINAL_RUN_STATUSES:
                s.execute(delete(Job).where(Job.run_id == run_id))
                return
            if run.status == "queued" and run.cancel_requested:
                self._finish(s, run, "cancelled", ended_by="cancel")
                return
            run.status = "running"
            run.started_at = run.started_at or utcnow()

        while True:
            self._check_lease()
            outcome = self._advance(run_id)
            if outcome != "continue":
                return

    def _advance(self, run_id: str) -> str:
        """Execute (or resume) exactly one node. Returns 'continue' or 'stop'."""
        with session_scope(self.sf) as s:
            self._fence(s, run_id)
            run = s.get(Run, run_id)
            if run.status in TERMINAL_RUN_STATUSES:
                s.execute(delete(Job).where(Job.run_id == run_id))
                return "stop"
            if run.cancel_requested:
                self._finish(s, run, "cancelled", ended_by="cancel")
                return "stop"
            defn = run.definition_snapshot
            nodes = {n["id"]: n for n in defn["nodes"]}
            if run.current_node_id is None:
                self._finish(s, run, "succeeded")
                return "stop"
            node = nodes[run.current_node_id]
            last = s.scalar(select(Step).where(Step.run_id == run_id).order_by(Step.sequence.desc()).limit(1))

            if last is not None and last.status in ("running", "waiting") and last.node_id == node["id"]:
                step = last  # resume the in-flight / waiting step
                if step.status == "running":
                    step.meta = {**(step.meta or {}), "resumed_after_crash": True}
            else:
                limits = defn.get("limits") or {}
                max_steps = int(limits.get("max_steps") or 0)
                if max_steps and run.steps_executed >= max_steps:
                    self._finish(s, run, "failed", error={
                        "code": "max_steps_exceeded", "node_id": node["id"],
                        "message": f"Run exceeded its step cap: limits.max_steps={max_steps} "
                                   f"(executed {run.steps_executed} steps; next node '{node['id']}' not run)"})
                    return "stop"
                max_tokens = int(limits.get("max_ai_tokens") or 0)
                if node["type"] == "ai" and max_tokens and run.ai_tokens_used >= max_tokens:
                    self._finish(s, run, "failed", error={
                        "code": "max_ai_tokens_exceeded", "node_id": node["id"],
                        "message": f"Run exhausted its AI token budget: limits.max_ai_tokens={max_tokens}"})
                    return "stop"
                seq = (last.sequence + 1) if last else 1
                step = Step(run_id=run_id, sequence=seq, node_id=node["id"], node_type=node["type"],
                            status="running", attempt=0, attempts_log=[], started_at=utcnow())
                if is_side_effect(node):
                    step.idempotency_key = f"{run_id}:{node['id']}:{seq}"
                s.add(step)
                run.steps_executed += 1
            s.flush()
            step_id = step.id
            context = self._context(s, run)

        if node["type"] == "approval":
            return self._approval(run_id, step_id, node, context)
        if node["type"] == "delay":
            return self._delay(run_id, step_id, node)
        if requires_approval(node["type"]) and not self._has_approval(run_id):
            return self._fail_step(run_id, step_id, node, code="approval_required",
                                   message=f"Node '{node['id']}' ({node['type']}) requires an approved approval earlier "
                                           "in this run; none exists. Refusing to execute (engine-enforced gate).")
        return self._execute(run_id, step_id, node, context)

    def _context(self, s, run: Run) -> dict:
        outputs = {}
        for st in s.scalars(select(Step).where(Step.run_id == run.id, Step.status == "succeeded").order_by(Step.sequence)):
            outputs[st.node_id] = {"output": st.output or {}}
        return {"trigger": {"type": run.trigger_type, "body": run.input or {}}, "nodes": outputs}

    def _has_approval(self, run_id: str) -> bool:
        with session_scope(self.sf) as s:
            return s.scalar(select(Approval.id).where(Approval.run_id == run_id, Approval.status == "approved").limit(1)) is not None

    def _finish(self, s, run: Run, status: str, error: dict | None = None, ended_by: str | None = None):
        run.status = status
        run.error = error
        run.ended_by = ended_by or status
        run.finished_at = utcnow()
        if status == "cancelled":
            s.execute(update(Approval).where(Approval.run_id == run.id, Approval.status == "pending")
                      .values(status="cancelled", decided_at=utcnow(), decided_by="system:cancel"))
        s.execute(delete(Job).where(Job.run_id == run.id))

    def _next_of(self, node: dict, output: dict | None) -> str | None:
        if node["type"] == "condition":
            return node.get("on_true") if (output or {}).get("result") else node.get("on_false")
        return node.get("next")

    def _complete_step(self, run_id, step_id, node, output, tokens=(None, None), meta=None):
        with session_scope(self.sf) as s:
            self._fence(s, run_id)
            step, run = s.get(Step, step_id), s.get(Run, run_id)
            step.status, step.output = "succeeded", output
            step.finished_at = utcnow()
            step.duration_ms = int((step.finished_at - aware(step.started_at)).total_seconds() * 1000)
            if tokens[0] is not None:
                step.tokens_prompt, step.tokens_completion = tokens
                run.ai_tokens_used += (tokens[0] or 0) + (tokens[1] or 0)
            if meta:
                step.meta = {**(step.meta or {}), **meta}
            run.current_node_id = self._next_of(node, output)
        return "continue"

    def _fail_step(self, run_id, step_id, node, code, message, meta=None, tokens=(None, None)):
        with session_scope(self.sf) as s:
            self._fence(s, run_id)
            step, run = s.get(Step, step_id), s.get(Run, run_id)
            step.status, step.error = "failed", message
            step.finished_at = utcnow()
            step.duration_ms = int((step.finished_at - aware(step.started_at)).total_seconds() * 1000)
            if tokens[0] is not None:
                step.tokens_prompt, step.tokens_completion = tokens
                run.ai_tokens_used += (tokens[0] or 0) + (tokens[1] or 0)
            if meta:
                step.meta = {**(step.meta or {}), **meta}
            self._finish(s, run, "failed", error={"code": code, "node_id": node["id"], "message": message})
        return "stop"

    # ------------------------------------------------------- special nodes
    def _approval(self, run_id, step_id, node, context) -> str:
        """First visit: create a pending Approval and park the run (job removed;
        only the approve API re-enqueues it). Revisit: continue if approved."""
        try:
            message = str(resolve(node["params"]["message"], context))
        except TemplateError as e:
            return self._fail_step(run_id, step_id, node, "template_error", str(e))

        with session_scope(self.sf) as s:
            self._fence(s, run_id)
            step, run = s.get(Step, step_id), s.get(Run, run_id)
            if step.approval_id is None:
                flags = sorted({sig for st in s.scalars(select(Step).where(Step.run_id == run_id, Step.node_type == "ai"))
                                for sig in (((st.meta or {}).get("ai") or {}).get("injection_signals") or [])})
                if flags:
                    # Tell the human approver the evidence came from flagged input. The
                    # gate itself does not depend on this: approval is still required.
                    message = (f"[SECURITY WARNING: AI input in this run was flagged for possible prompt "
                               f"injection ({', '.join(flags)}); verify independently before approving] {message}")
                apr = Approval(run_id=run_id, node_id=node["id"], step_sequence=step.sequence, message=message)
                s.add(apr)
                s.flush()
                step.approval_id, step.status, step.attempt = apr.id, "waiting", 1
                step.resolved_input = {"message": message}
                run.status = "waiting_approval"
                s.execute(delete(Job).where(Job.run_id == run_id))
                return "stop"
            apr = s.get(Approval, step.approval_id)
            if apr.status == "pending":
                run.status = "waiting_approval"
                s.execute(delete(Job).where(Job.run_id == run_id))
                return "stop"
            if apr.status != "approved":  # rejected/cancelled: the API already ended the run
                s.execute(delete(Job).where(Job.run_id == run_id))
                return "stop"
            output = {"decision": "approved", "decided_by": apr.decided_by, "approval_id": apr.id,
                      "decided_at": aware(apr.decided_at).isoformat() if apr.decided_at else None}
        return self._complete_step(run_id, step_id, node, output)

    def _delay(self, run_id, step_id, node) -> str:
        """Durable delay: persist resume_at and release the job until then, so a
        worker restart during the delay neither loses nor restarts it."""
        with session_scope(self.sf) as s:
            self._fence(s, run_id)
            step = s.get(Step, step_id)
            if step.resume_at is None:
                try:
                    seconds = float(resolve(node["params"]["seconds"], {}))
                except (TypeError, ValueError, TemplateError):
                    seconds = None
                if seconds is None or seconds < 0:
                    pass
                else:
                    step.resume_at = utcnow() + timedelta(seconds=seconds)
                    step.resolved_input = {"seconds": seconds}
                    step.status, step.attempt = "waiting", 1
            if step.resume_at is not None:
                resume_at = aware(step.resume_at)
                if resume_at > utcnow():
                    enqueue(s, run_id, available_at=resume_at)  # releases the lease
                    return "stop"
        if step.resume_at is None:
            return self._fail_step(run_id, step_id, node, "invalid_param", "delay.seconds must be a non-negative number")
        return self._complete_step(run_id, step_id, node, {"waited_seconds": step.resolved_input.get("seconds")})

    # ---------------------------------------------------------- generic nodes
    def _execute(self, run_id, step_id, node, context) -> str:
        params = node.get("params") or {}
        try:
            if node["type"] == "ai":
                resolved = {"prompt": resolve(params["prompt"], context), "output_schema": params["output_schema"]}
            else:
                resolved = resolve(params, context)
        except TemplateError as e:
            return self._fail_step(run_id, step_id, node, "template_error", str(e))

        with session_scope(self.sf) as s:
            self._fence(s, run_id)
            step = s.get(Step, step_id)
            step.resolved_input = resolved
            idem_key = step.idempotency_key
            prior_attempts = step.attempt or 0  # >0 when resuming a step a dead worker had started

        retry = node.get("retry") or {}
        # A resumed step gets a fresh retry budget, but attempt numbers keep counting
        # so the trace shows the pre-crash attempt(s) too.
        max_attempts = prior_attempts + int(retry.get("max_attempts", config.DEFAULT_MAX_ATTEMPTS))
        state = {"attempt": prior_attempts}

        def with_retries(fn):
            while True:
                self._check_lease()
                state["attempt"] += 1
                attempt = state["attempt"]
                t0 = time.monotonic()
                with session_scope(self.sf) as s:
                    self._fence(s, run_id)
                    s.get(Step, step_id).attempt = attempt
                try:
                    result = fn()
                    self._log_attempt(run_id, step_id, attempt, t0, None)
                    return result
                except TransientError as e:
                    self._log_attempt(run_id, step_id, attempt, t0, str(e))
                    if attempt >= max_attempts:
                        raise PermanentError(f"gave up after {attempt} attempts: {e}") from e
                    backoff = min(config.BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)), config.BACKOFF_MAX_SECONDS)
                    backoff += random.uniform(0, backoff * 0.2)
                    self.sleep(backoff)
                except PermanentError as e:
                    self._log_attempt(run_id, step_id, attempt, t0, str(e))
                    raise

        try:
            if node["type"] == "ai":
                result = run_ai_node(self.provider, resolved["prompt"], resolved["output_schema"], with_retries)
                return self._complete_step(run_id, step_id, node, result["output"],
                                           tokens=(result["tokens_prompt"], result["tokens_completion"]),
                                           meta={"ai": result["meta"]})
            if node["type"] == "condition":
                return self._complete_step(run_id, step_id, node, with_retries(lambda: evaluate_condition(resolved)))
            output = with_retries(lambda: self._call_external(node, resolved, idem_key))
            return self._complete_step(run_id, step_id, node, output)
        except LeaseLost:
            raise
        except PermanentError as e:
            ai_meta = getattr(e, "ai_meta", None)
            tokens = (ai_meta["tokens_prompt"], ai_meta["tokens_completion"]) if ai_meta else (None, None)
            code = getattr(e, "code", None) or ("ai_schema_validation_failed" if ai_meta else "node_failed")
            return self._fail_step(run_id, step_id, node, code, str(e),
                                   meta={"ai": ai_meta} if ai_meta else None, tokens=tokens)
        except Exception as e:
            # Defence against poison runs: an unexpected bug or malformed data in
            # one node fails that run cleanly instead of crashing the worker on
            # every reclaim. (LeaseLost is re-raised above; BaseException such as
            # KeyboardInterrupt/SystemExit is not caught.)
            log.exception("unexpected error executing node %s of %s", node.get("id"), run_id)
            return self._fail_step(run_id, step_id, node, "internal_error",
                                   f"unexpected {type(e).__name__} while executing node '{node.get('id')}'")

    def _log_attempt(self, run_id, step_id, attempt, t0, error):
        with session_scope(self.sf) as s:
            self._fence(s, run_id)
            step = s.get(Step, step_id)
            step.attempts_log = list(step.attempts_log or []) + [{
                "attempt": attempt, "ok": error is None, "error": error,
                "duration_ms": int((time.monotonic() - t0) * 1000), "at": utcnow().isoformat()}]

    def _call_external(self, node: dict, p: dict, idem_key: str | None) -> dict:
        t = node["type"]
        if t == "http_request":
            method = str(p["method"]).upper()
            headers = {str(k): str(v) for k, v in (p.get("headers") or {}).items()}
            if method != "GET" and idem_key:
                headers["Idempotency-Key"] = idem_key
            url = world_url(str(p["url"]))
            check_egress(url)  # SSRF guard on the *resolved* URL; raises EgressBlocked (permanent)
            resp = self._request(method, url, headers, p.get("body") if method != "GET" else None)
            return {"status": resp.status_code, "body": _body(resp), **_replayed(resp)}
        if t == "notify":
            if p["channel"] == "email":
                path, payload = "/email/send", {"to": p["to"], "message": p["message"]}
                if p.get("subject"):
                    payload["subject"] = p["subject"]
            else:
                path, payload = "/chat/message", {"channel": p["to"], "message": p["message"]}
            resp = self._request("POST", config.MOCK_WORLD_URL + path, {"Idempotency-Key": idem_key}, payload)
            b = _body(resp) if isinstance(_body(resp), dict) else {}
            return {"delivered": bool(b.get("delivered")), "notification_id": b.get("notification_id"), **_replayed(resp)}
        if t == "order_action":
            action = p["action"]
            path = f"/orders/{p['order_id']}/{'refund' if action == 'refund' else 'replacement'}"
            payload = {"amount_usd": p["amount_usd"]} if action == "refund" and p.get("amount_usd") is not None else {}
            resp = self._request("POST", config.MOCK_WORLD_URL + path, {"Idempotency-Key": idem_key}, payload)
            b = _body(resp) if isinstance(_body(resp), dict) else {}
            return {"status": b.get("status"), "reference_id": b.get("reference_id"), **_replayed(resp)}
        raise PermanentError(f"no executor for node type '{t}'")

    def _request(self, method, url, headers, body):
        try:
            # follow_redirects=False: a 3xx is returned as-is, so an allowed host can't
            # redirect the worker to a destination the egress policy would block.
            resp = self.http.request(method, url, headers=headers, json=body,
                                     timeout=config.HTTP_TIMEOUT_SECONDS, follow_redirects=False)
        except httpx.TimeoutException as e:
            raise TransientError(f"{method} {url} timed out after {config.HTTP_TIMEOUT_SECONDS}s") from e
        except httpx.TransportError as e:
            raise TransientError(f"{method} {url} failed: {type(e).__name__}") from e
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"{method} {url} returned {resp.status_code}")
        if resp.status_code >= 400:
            raise PermanentError(f"{method} {url} returned {resp.status_code}: {_error_text(resp)}")
        return resp


def _body(resp: httpx.Response):
    try:
        return resp.json()
    except ValueError:
        return resp.text[:2000]


def _replayed(resp: httpx.Response) -> dict:
    return {"replayed": True} if resp.headers.get("x-mockworld-replayed") == "true" else {}


def _error_text(resp: httpx.Response) -> str:
    b = _body(resp)
    if isinstance(b, dict) and isinstance(b.get("error"), dict):
        return str(b["error"].get("message", ""))[:300]
    return str(b)[:300]


def _num(v):
    if isinstance(v, bool):
        raise ValueError
    return float(v)


def evaluate_condition(p: dict) -> dict:
    left, op, right = p["left"], p["op"], p["right"]
    if op in ("greater_than", "less_than"):
        try:
            lnum, rnum = _num(left), _num(right)
        except (TypeError, ValueError):
            raise PermanentError(f"condition '{op}' needs numeric operands; got {left!r} and {right!r}")
        return {"result": lnum > rnum if op == "greater_than" else lnum < rnum}

    def norm(v):
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v)

    if op == "equals":
        return {"result": norm(left) == norm(right)}
    if op == "not_equals":
        return {"result": norm(left) != norm(right)}
    if op == "contains":
        if isinstance(left, (list, dict)):
            return {"result": right in left}
        return {"result": norm(right) in norm(left)}
    raise PermanentError(f"unknown condition op '{op}'")
