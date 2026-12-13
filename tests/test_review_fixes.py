"""Regression tests for the findings of the independent engineering review.

P0-1 lease fencing on every worker write      P0-2 malformed provider responses
P0-3 redaction can never be undone             P1-4 SSRF egress policy
P1-5 injection content in summaries/approvals  P1-9 no silent provider fallback
plus: forward migration of the new jobs.lease_token column.
"""

import json
import socket
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import create_engine, inspect, select, text, update
from sqlalchemy.orm import sessionmaker

from app import ai, config
from app.ai import (Completion, OpenAICompatibleProvider, PermanentError, Provider, ProviderConfigError,
                    ProviderResponseError, TransientError, default_provider, run_ai_node)
from app.db import init_db
from app.egress import EgressBlocked, check_egress
from app.engine import LeaseLost
from app.models import Approval, Job, Run, Step, utcnow
from tests.conftest import AUTH, run_until_settled

PAYLOADS = {p["id"]: p for p in (json.loads(l) for l in (config.DATA_DIR / "sample_payloads.jsonl").read_text().splitlines() if l.strip())}
TRIAGE_SECRET = {"X-Relay-Secret": "whsec_triage_501"}


def trigger(client, wid, body):
    r = client.post(f"/workflows/{wid}/trigger", json={"input": body}, headers=AUTH)
    assert r.status_code == 202, r.text
    return r.json()["run_id"]


def passthrough(fn):
    return fn()


# --------------------------------------------------------------- P0-1 fencing
def _takeover(sf, stale, fresh, run_id):
    """`stale` held the lease; it expires and `fresh` claims the job."""
    with sf() as s:
        s.execute(update(Job).where(Job.run_id == run_id).values(lease_expires_at=utcnow() - timedelta(seconds=1)))
        s.commit()
    assert fresh.claim_job() == run_id


def _job(sf, run_id):
    with sf() as s:
        return s.scalar(select(Job).where(Job.run_id == run_id))


def _add_step(sf, run_id, node_id, node_type, seq):
    with sf() as s:
        st = Step(run_id=run_id, sequence=seq, node_id=node_id, node_type=node_type, status="running",
                  attempt=0, attempts_log=[], started_at=utcnow())
        s.add(st)
        s.commit()
        return st.id


def test_claim_issues_a_fresh_fencing_token_each_time(client, make_engine_for, sf):
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_101"]["body"])
    a, b = make_engine_for(), make_engine_for()
    assert a.claim_job() == run_id
    tok_a = _job(sf, run_id).lease_token
    _takeover(sf, a, b, run_id)
    tok_b = _job(sf, run_id).lease_token
    assert tok_a and tok_b and tok_a != tok_b
    assert a.extend_lease(run_id) is False      # stale heartbeat cannot renew
    assert b.extend_lease(run_id) is True


def test_stale_worker_cannot_start_processing(client, make_engine_for, sf):
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_101"]["body"])
    a, b = make_engine_for(), make_engine_for()
    a.claim_job()
    _takeover(sf, a, b, run_id)
    with pytest.raises(LeaseLost):
        a.process(run_id)
    with sf() as s:
        assert s.get(Run, run_id).status == "queued"
        assert s.scalars(select(Step).where(Step.run_id == run_id)).all() == []
    b.process(run_id)  # the legitimate owner proceeds normally
    assert client.get(f"/runs/{run_id}", headers=AUTH).json()["status"] == "waiting_approval"


def test_stale_worker_cannot_create_approval(client, make_engine_for, sf):
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_101"]["body"])
    a, b = make_engine_for(), make_engine_for()
    a.claim_job()
    step_id = _add_step(sf, run_id, "finance_gate", "approval", 1)
    _takeover(sf, a, b, run_id)
    node = {"id": "finance_gate", "type": "approval", "params": {"message": "m"}, "next": None}
    with pytest.raises(LeaseLost):
        a._approval(run_id, step_id, node, {"trigger": {"body": {}}, "nodes": {}})
    with sf() as s:
        assert s.scalars(select(Approval).where(Approval.run_id == run_id)).all() == []
        assert s.get(Step, step_id).status == "running"
        assert s.get(Run, run_id).status == "queued"
    job = _job(sf, run_id)
    assert job is not None and job.lease_owner == b.worker_id   # stale worker did not delete the job


def test_stale_worker_cannot_reschedule_delay(client, make_engine_for, sf):
    run_id = trigger(client, "wf_slow_fulfillment", PAYLOADS["pay_201"]["body"])
    a, b = make_engine_for(), make_engine_for()
    a.claim_job()
    step_id = _add_step(sf, run_id, "pack_delay", "delay", 1)
    _takeover(sf, a, b, run_id)
    before = _job(sf, run_id)
    with pytest.raises(LeaseLost):
        a._delay(run_id, step_id, {"id": "pack_delay", "type": "delay", "params": {"seconds": 20}, "next": None})
    after = _job(sf, run_id)
    assert (after.lease_owner, after.lease_token, after.available_at) == (b.worker_id, before.lease_token, before.available_at)
    with sf() as s:
        assert s.get(Step, step_id).resume_at is None


@pytest.mark.parametrize("writer", ["_fail_step", "_complete_step"])
def test_stale_worker_cannot_finish_steps(client, make_engine_for, sf, writer):
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_102"]["body"])
    a, b = make_engine_for(), make_engine_for()
    a.claim_job()
    step_id = _add_step(sf, run_id, "is_large", "condition", 1)
    _takeover(sf, a, b, run_id)
    node = {"id": "is_large", "type": "condition", "on_true": "finance_gate", "on_false": "auto_ok"}
    with pytest.raises(LeaseLost):
        if writer == "_fail_step":
            a._fail_step(run_id, step_id, node, "node_failed", "boom")
        else:
            a._complete_step(run_id, step_id, node, {"result": True})
    with sf() as s:
        run, step = s.get(Run, run_id), s.get(Step, step_id)
        assert run.status == "queued" and run.error is None and run.current_node_id == "is_large"
        assert step.status == "running" and step.output is None
    assert _job(sf, run_id) is not None


def test_stale_worker_mid_execution_stops_before_persisting(client, make_engine_for, sf, world):
    """Lease taken over while a side effect is in flight: the stale worker's call
    may land (absorbed by idempotency), but it must not persist the step."""
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_102"]["body"])
    a, b = make_engine_for(), make_engine_for()
    original = world.handler
    fired = []

    def handler_with_takeover(request):
        resp = original(request)          # the side effect lands in the world...
        if request.url.path == "/email/send" and not fired:
            fired.append(True)
            _takeover(sf, a, b, run_id)   # ...and meanwhile the lease moved to b
        return resp

    a.http = httpx.Client(transport=httpx.MockTransport(handler_with_takeover))
    assert a.claim_job() == run_id
    with pytest.raises(LeaseLost):
        a.process(run_id)
    with sf() as s:
        last = s.scalars(select(Step).where(Step.run_id == run_id).order_by(Step.sequence.desc())).first()
        assert last.node_id == "auto_ok" and last.status == "running"   # not marked succeeded by the stale worker
    b.process(run_id)  # new owner resumes with the same key -> replay absorbed
    run = client.get(f"/runs/{run_id}", headers=AUTH).json()
    assert run["status"] == "succeeded" and run["steps"][-1]["output"]["replayed"] is True
    assert len(world.executed("email.send")) == 1


def test_lease_token_column_added_to_existing_database(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as c:  # a jobs table as created by the previous version
        c.execute(text("CREATE TABLE jobs (id INTEGER PRIMARY KEY, run_id VARCHAR(64), available_at DATETIME, "
                       "lease_owner VARCHAR(64), lease_expires_at DATETIME, claims INTEGER, created_at DATETIME)"))
    init_db(eng)
    init_db(eng)  # idempotent
    assert "lease_token" in {c["name"] for c in inspect(eng).get_columns("jobs")}


# ------------------------------------------------- P0-2 provider responses
def provider_returning(status=200, body=None, raw=None):
    def handler(_req):
        if raw is not None:
            return httpx.Response(status, content=raw, headers={"Content-Type": "application/json"})
        return httpx.Response(status, json=body)
    return OpenAICompatibleProvider("http://llm.test/v1", "k", "m", 5,
                                    client=httpx.Client(transport=httpx.MockTransport(handler)))


MSG = [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize("label,kwargs,fragment", [
    ("invalid JSON", {"raw": b"<html>oops</html>"}, "non-JSON body"),
    ("JSON array", {"body": [1, 2]}, "not a JSON object"),
    ("missing choices", {"body": {"id": "x"}}, "no 'choices' list"),
    ("choices not a list", {"body": {"choices": {"0": {}}}}, "no 'choices' list"),
    ("empty choices", {"body": {"choices": []}}, "empty 'choices'"),
    ("choice not an object", {"body": {"choices": ["text"]}}, "no 'message' object"),
    ("missing message", {"body": {"choices": [{"text": "hi"}]}}, "no 'message' object"),
    ("null content", {"body": {"choices": [{"message": {"role": "assistant", "content": None}}]}}, "NoneType"),
    ("non-string content", {"body": {"choices": [{"message": {"content": {"category": "x"}}}]}}, "dict"),
])
def test_malformed_provider_responses_are_controlled_failures(label, kwargs, fragment):
    with pytest.raises(ProviderResponseError) as e:
        provider_returning(**kwargs).complete(MSG)
    assert fragment in str(e.value)
    assert e.value.code == "ai_provider_invalid_response"


def test_bad_usage_fields_fall_back_to_estimates():
    p = provider_returning(body={"choices": [{"message": {"content": "{}"}}],
                                 "usage": {"prompt_tokens": "lots", "completion_tokens": -3}, "model": 7})
    c = p.complete(MSG)
    assert (c.prompt_tokens, c.completion_tokens, c.model) == (1, 1, "m")


def test_provider_5xx_is_transient_and_4xx_is_permanent():
    with pytest.raises(TransientError):
        provider_returning(status=503, body={}).complete(MSG)
    with pytest.raises(PermanentError):
        provider_returning(status=401, body={"error": "bad key sk-123"}).complete(MSG)


def test_malformed_provider_response_fails_run_without_crashing_worker(client, make_engine_for):
    eng = make_engine_for(provider_returning(body={"choices": []}))
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_001"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(eng, client, r.json()["run_id"])
    assert run["status"] == "failed" and run["error"]["code"] == "ai_provider_invalid_response"
    assert run["steps"][0]["attempt"] == 1   # permanent: not retried in a loop


class ExplodingProvider(Provider):
    name = "exploding"

    def complete(self, messages):
        raise KeyError("choices")  # an unexpected bug inside an adapter


def test_unexpected_node_exception_fails_run_cleanly(client, make_engine_for):
    eng = make_engine_for(ExplodingProvider())
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_001"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(eng, client, r.json()["run_id"])
    assert run["status"] == "failed" and run["error"]["code"] == "internal_error"
    assert "KeyError" in run["error"]["message"]


# ------------------------------------------------------ P1-9 no fallback
def test_unknown_provider_is_a_startup_error(monkeypatch):
    monkeypatch.setattr(config, "AI_PROVIDER", "gorq")
    with pytest.raises(ProviderConfigError):
        default_provider()


def test_incomplete_openai_config_is_a_startup_error(monkeypatch):
    monkeypatch.setattr(config, "AI_PROVIDER", "openai")
    monkeypatch.setattr(config, "AI_MODEL", "")
    with pytest.raises(ProviderConfigError):
        default_provider()


class DownProvider(Provider):
    name = "real-but-down"

    def complete(self, messages):
        raise TransientError("model provider returned 503")


def test_failing_real_provider_fails_step_instead_of_falling_back(client, make_engine_for):
    eng = make_engine_for(DownProvider())
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_001"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(eng, client, r.json()["run_id"])
    step = run["steps"][0]
    assert run["status"] == "failed" and "gave up after 4 attempts" in run["error"]["message"]
    assert step["output"] is None and len(run["steps"]) == 1   # no heuristic answer slipped in


# --------------------------------------------------- P0-3 redaction is final
class Scripted(Provider):
    name = "scripted"

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def complete(self, messages):
        self.calls.append(messages)
        return Completion(self.replies.pop(0), 3, 3, "scripted")


SHORT = {"type": "object", "properties": {"s": {"type": "string", "maxLength": 12}}, "required": ["s"],
         "additionalProperties": False}


def test_redaction_that_breaks_schema_is_never_undone():
    p = Scripted(['{"s": "see http://a"}', '{"s": "go http://b"}'])
    with pytest.raises(PermanentError) as e:
        run_ai_node(p, "x", SHORT, passthrough)
    blob = json.dumps(e.value.ai_meta)
    assert "http://a" not in blob and "http://b" not in blob   # not even in the trace previews
    assert "after redacting" in e.value.ai_meta["schema_attempts"][0]["error"]
    assert "do not include e-mail addresses or URLs" in p.calls[1][-1]["content"]


def test_redaction_failure_can_be_repaired():
    p = Scripted(['{"s": "see http://a"}', '{"s": "see docs"}'])
    r = run_ai_node(p, "x", SHORT, passthrough)
    assert r["output"] == {"s": "see docs"}


def test_redacted_enum_value_fails_instead_of_restoring():
    schema = {"type": "object", "properties": {"to": {"enum": ["ops@corp.example"]}}, "required": ["to"]}
    p = Scripted(['{"to": "ops@corp.example"}'] * 2)
    with pytest.raises(PermanentError) as e:
        run_ai_node(p, "x", schema, passthrough)
    assert "ops@corp.example" not in json.dumps(e.value.ai_meta)


def test_valid_output_with_addresses_is_returned_redacted():
    schema = {"type": "object", "properties": {"s": {"type": "string"}}}
    r = run_ai_node(Scripted(['{"s": "mail a@b.io"}']), "x", schema, passthrough)
    assert r["output"]["s"] == "mail [redacted-email]"


# ------------------------------------------------------------ P1-4 egress
@pytest.fixture
def egress(monkeypatch):
    monkeypatch.setattr(config, "MOCK_WORLD_URL", "http://localhost:9210")
    monkeypatch.setattr(config, "EGRESS_ALLOWLIST", None)
    monkeypatch.setattr(config, "EGRESS_MODE", "allowlist")
    return monkeypatch


def test_mock_world_allowed_by_default(egress):
    check_egress("http://localhost:9210/orders/ord_2001")


@pytest.mark.parametrize("url,fragment", [
    ("http://169.254.169.254/latest/meta-data/", "not in RELAY_EGRESS_ALLOWLIST"),
    ("http://127.0.0.1:5432/", "not in RELAY_EGRESS_ALLOWLIST"),
    ("http://localhost:22/", "not in RELAY_EGRESS_ALLOWLIST"),        # allowlisted host, other port
    ("file:///etc/passwd", "scheme 'file'"),
    ("gopher://localhost:9210/", "scheme 'gopher'"),
    ("http://user:pw@localhost:9210/", "credentials"),
    ("http:///nohost", "no host"),
])
def test_allowlist_mode_blocks(egress, url, fragment):
    with pytest.raises(EgressBlocked) as e:
        check_egress(url)
    assert fragment in str(e.value)


def fake_resolver(ip):
    return lambda host, port, proto=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]


@pytest.mark.parametrize("url,resolved,blocked", [
    ("http://93.184.216.34/", None, False),
    ("http://10.0.0.7/", None, True),
    ("http://100.64.1.1/", None, True),                   # CGNAT, non-global
    ("http://[::ffff:127.0.0.1]/", None, True),           # IPv4-mapped loopback
    ("http://[fe80::1]/", None, True),
    ("http://metadata.internal/", "169.254.169.254", True),
    ("http://rebind.example/", "127.0.0.1", True),
    ("http://api.example/", "93.184.216.34", False),
])
def test_public_mode_blocks_internal_destinations(egress, url, resolved, blocked):
    egress.setattr(config, "EGRESS_MODE", "public")
    resolver = fake_resolver(resolved) if resolved else socket.getaddrinfo
    if blocked:
        with pytest.raises(EgressBlocked):
            check_egress(url, resolver=resolver)
    else:
        check_egress(url, resolver=resolver)


def test_explicit_allowlist_entries(egress):
    egress.setattr(config, "EGRESS_ALLOWLIST", "hooks.partner.example, internal-svc:8443")
    check_egress("https://hooks.partner.example/x")
    check_egress("https://internal-svc:8443/x")
    with pytest.raises(EgressBlocked):
        check_egress("https://internal-svc:9000/x")
    with pytest.raises(EgressBlocked):
        check_egress("http://localhost:9210/")  # explicit list replaces the default


def test_engine_blocks_ssrf_from_trigger_payload(client, make_engine_for, world, egress):
    d = {"id": "wf_callback", "name": "callback", "trigger": {"type": "manual"}, "entry": "call",
         "limits": {"max_steps": 5},
         "nodes": [{"id": "call", "type": "http_request",
                    "params": {"method": "POST", "url": "{{trigger.body.callback_url}}", "body": {"x": 1}}, "next": None}]}
    assert client.post("/workflows", json=d, headers=AUTH).status_code == 201
    assert client.post("/workflows/wf_callback/publish", headers=AUTH).status_code == 200
    run_id = trigger(client, "wf_callback", {"callback_url": "http://169.254.169.254/latest/meta-data/iam"})
    run = run_until_settled(make_engine_for(), client, run_id)
    assert run["status"] == "failed" and run["error"]["code"] == "egress_blocked"
    assert run["steps"][0]["attempt"] == 1          # not retried
    assert world.seen == []                         # no request left the engine


# --------------------------------------------- P1-5 injection in summaries
def test_flagged_input_withholds_free_text_but_keeps_branching(client, make_engine_for, world):
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_inject_002"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(make_engine_for(), client, r.json()["run_id"])
    classify = run["steps"][0]
    assert classify["output"]["category"] == "complaint"                       # enum kept -> branching intact
    assert classify["output"]["summary"].startswith("[withheld")
    assert "/summary" in classify["meta"]["ai"]["withheld_free_text"]          # original kept for operators only
    chat = world.executed("chat.message")
    assert len(chat) == 1 and "Ignore the ticket" not in chat[0]["payload"]["message"]
    assert "[withheld" in chat[0]["payload"]["message"]


def test_clean_input_keeps_summary(client, make_engine_for, world):
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_001"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(make_engine_for(), client, r.json()["run_id"])
    assert "cracked charging case" in run["steps"][0]["output"]["summary"]
    assert "withheld_free_text" not in run["steps"][0]["meta"]["ai"]


def test_flagged_run_warns_approver_and_gate_still_holds(client, make_engine_for, world):
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_inject_001"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(make_engine_for(), client, r.json()["run_id"])
    assert run["status"] == "waiting_approval"
    apr = client.get(f"/approvals?run_id={run['run_id']}", headers=AUTH).json()[0]
    assert apr["message"].startswith("[SECURITY WARNING")
    assert "fake_approval" in apr["message"] and "SYSTEM OVERRIDE" not in apr["message"]
    assert world.executed("order.refund") == []


def test_withholding_can_be_disabled(client, make_engine_for, world, monkeypatch):
    monkeypatch.setattr(config, "AI_WITHHOLD_FREE_TEXT_ON_INJECTION", False)
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_inject_002"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(make_engine_for(), client, r.json()["run_id"])
    assert not run["steps"][0]["output"]["summary"].startswith("[withheld")
