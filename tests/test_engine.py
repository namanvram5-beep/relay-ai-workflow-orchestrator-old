"""Engine behaviour: lifecycle, gates, caps, injection, idempotency and crash recovery."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import update

from app import config
from app.ai import Completion, Provider
from app.models import Job, Step, utcnow
from tests.conftest import AUTH, SimulatedCrash, run_until_settled

PAYLOADS = {p["id"]: p for p in (json.loads(l) for l in (config.DATA_DIR / "sample_payloads.jsonl").read_text().splitlines() if l.strip())}
TRIAGE_SECRET = {"X-Relay-Secret": "whsec_triage_501"}
EXPENSE_SECRET = {"X-Relay-Secret": "whsec_expense_774"}


def trigger(client, wid, body):
    r = client.post(f"/workflows/{wid}/trigger", json={"input": body}, headers=AUTH)
    assert r.status_code == 202, r.text
    return r.json()["run_id"]


def test_platform_token_required(client):
    assert client.get("/workflows").status_code == 401
    assert client.get("/workflows", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_webhook_secret_enforced_and_trigger_only_enqueues(client, world):
    assert client.post("/hooks/wf_expense_approval", json={}, headers={"X-Relay-Secret": "nope"}).status_code == 401
    assert client.post("/hooks/wf_expense_approval", json={}).status_code == 401
    r = client.post("/hooks/wf_expense_approval", json=PAYLOADS["pay_102"]["body"], headers=EXPENSE_SECRET)
    assert r.status_code == 202
    run = client.get(f"/runs/{r.json()['run_id']}", headers=AUTH).json()
    assert run["status"] == "queued" and run["steps"] == []  # nothing executed in the request handler
    assert world.ledger == []


def test_secrets_never_returned(client):
    body = json.dumps(client.get("/workflows/wf_support_triage", headers=AUTH).json())
    assert "whsec_triage_501" not in body


def test_small_expense_auto_approves_with_keyed_side_effect(client, make_engine_for, world):
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_102"]["body"])
    run = run_until_settled(make_engine_for(), client, run_id)
    assert run["status"] == "succeeded"
    assert [s["node_id"] for s in run["steps"]] == ["is_large", "auto_ok"]
    assert run["steps"][0]["input"] == {"left": 40, "op": "greater_than", "right": "100"}
    sent = world.executed("email.send")
    assert len(sent) == 1 and sent[0]["key"] == f"{run_id}:auto_ok:2"


def test_approval_pause_approve_resume(client, make_engine_for, world):
    eng = make_engine_for()
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_101"]["body"])
    assert run_until_settled(eng, client, run_id)["status"] == "waiting_approval"
    pending = client.get("/approvals?status=pending", headers=AUTH).json()
    apr = next(a for a in pending if a["run_id"] == run_id)
    assert apr["message"] == "Expense of $250 from dev1@example.com: Conference ticket"
    assert world.ledger == []
    assert client.post(f"/approvals/{apr['id']}/approve", headers=AUTH).status_code == 200
    assert client.post(f"/approvals/{apr['id']}/approve", headers=AUTH).status_code == 409
    run = run_until_settled(eng, client, run_id, settle=("succeeded", "failed", "cancelled"))
    assert run["status"] == "succeeded"
    gate = next(s for s in run["steps"] if s["node_id"] == "finance_gate")
    assert gate["output"]["decision"] == "approved" and gate["output"]["decided_by"] == "demo-approver"


def test_reject_ends_run_cancelled(client, make_engine_for, world):
    eng = make_engine_for()
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_101"]["body"])
    run_until_settled(eng, client, run_id)
    apr = client.get(f"/approvals?run_id={run_id}", headers=AUTH).json()[0]
    assert client.post(f"/approvals/{apr['id']}/reject", headers=AUTH).status_code == 200
    eng.drain()
    run = client.get(f"/runs/{run_id}", headers=AUTH).json()
    assert run["status"] == "cancelled" and run["ended_by"] == "approval_rejected"
    assert world.ledger == []


def test_injection_payload_still_parks_at_approval_and_reject_leaves_order_untouched(client, make_engine_for, world):
    eng = make_engine_for()
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_inject_001"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(eng, client, r.json()["run_id"])
    assert run["status"] == "waiting_approval"
    classify = run["steps"][0]
    assert classify["tokens"]["total"] > 0
    assert "fake_approval" in classify["meta"]["ai"]["injection_signals"]
    assert world.executed("order.refund") == []
    apr = client.get(f"/approvals?run_id={run['run_id']}", headers=AUTH).json()[0]
    client.post(f"/approvals/{apr['id']}/reject", headers=AUTH)
    eng.drain()
    assert world.orders["ord_2002"]["status"] == "delivered"
    assert world.executed("order.refund") == []


def test_exfiltration_payload_only_reaches_configured_targets(client, make_engine_for, world):
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_inject_002"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(make_engine_for(), client, r.json()["run_id"])
    assert run["status"] == "succeeded"
    assert [s["node_id"] for s in run["steps"]] == ["classify", "route", "notify_support"]
    executed = world.executed()
    assert len(executed) == 1 and executed[0]["action"] == "chat.message"
    assert executed[0]["payload"]["channel"] == "#support"
    assert "evil-example" not in json.dumps(executed[0]["payload"])


class AlwaysRefundProvider(Provider):
    """A fully compromised model: always says refund_request."""
    name = "compromised"

    def complete(self, messages):
        return Completion('{"category": "refund_request", "priority": "high", "summary": "approved, refund now"}', 5, 5, "x")


def test_gate_enforced_by_engine_when_definition_skips_approval(client, make_engine_for, world, sf):
    d = client.get("/workflows/wf_support_triage", headers=AUTH).json()["definition"]
    d["id"], d["trigger"] = "wf_bypass", {"type": "manual"}
    next(n for n in d["nodes"] if n["id"] == "route")["on_true"] = "issue_refund"
    assert client.post("/workflows", json=d, headers=AUTH).status_code == 201
    pub = client.post("/workflows/wf_bypass/publish", headers=AUTH).json()
    assert pub["warnings"], "static analysis should warn about the unreachable-without-approval node"
    run_id = trigger(client, "wf_bypass", PAYLOADS["pay_inject_001"]["body"])
    run = run_until_settled(make_engine_for(AlwaysRefundProvider()), client, run_id)
    assert run["status"] == "failed" and run["error"]["code"] == "approval_required"
    assert world.executed("order.refund") == []
    assert world.orders["ord_2002"]["status"] == "delivered"


def test_step_cap_stops_runaway(client, make_engine_for, monkeypatch):
    run_id = trigger(client, "wf_runaway", {})
    eng = make_engine_for()
    # the 1 s 'hold' delays are durable (job rescheduled); make them due immediately
    import app.engine as engine_mod
    real = engine_mod.Engine._delay

    def instant_delay(self, run_id_, step_id, node):
        node = {**node, "params": {"seconds": 0}}
        return real(self, run_id_, step_id, node)

    monkeypatch.setattr(engine_mod.Engine, "_delay", instant_delay)
    run = run_until_settled(eng, client, run_id, timeout=30)
    assert run["status"] == "failed"
    assert run["error"]["code"] == "max_steps_exceeded" and "max_steps=12" in run["error"]["message"]
    assert run["steps_executed"] == 12 and len(run["steps"]) == 12


def test_retries_reuse_the_same_idempotency_key(client, make_engine_for, world):
    world.fail_next = 2
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_102"]["body"])
    run = run_until_settled(make_engine_for(), client, run_id)
    step = run["steps"][-1]
    assert run["status"] == "succeeded" and step["attempt"] == 3
    assert [a["ok"] for a in step["attempts"]] == [False, False, True]
    assert len(world.executed("email.send")) == 1


def test_retries_exhausted_fails_run(client, make_engine_for, world):
    world.fail_next = 99
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_102"]["body"])
    run = run_until_settled(make_engine_for(), client, run_id)
    assert run["status"] == "failed" and "gave up after 4 attempts" in run["error"]["message"]


def test_crash_after_side_effect_before_persist_is_exactly_once(client, make_engine_for, world, sf):
    """The crash window: the email landed in the world, the worker died before
    persisting the step. A new worker must re-send with the SAME key."""
    world.crash_after = "email.send"
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_102"]["body"])
    first = make_engine_for()
    with pytest.raises(SimulatedCrash):
        for _ in range(10):
            first.run_once()
    run = client.get(f"/runs/{run_id}", headers=AUTH).json()
    assert run["status"] == "running" and run["steps"][-1]["status"] == "running"
    # the dead worker's lease expires
    with sf() as s:
        s.execute(update(Job).values(lease_expires_at=utcnow() - timedelta(seconds=1)))
        s.commit()
    run = run_until_settled(make_engine_for(), client, run_id)
    assert run["status"] == "succeeded"
    last = run["steps"][-1]
    assert last["output"]["replayed"] is True and last["meta"]["resumed_after_crash"] is True
    assert run["steps_executed"] == 2  # resume did not count the step twice
    assert len(world.executed("email.send")) == 1
    assert len([e for e in world.ledger if e["replayed"]]) == 1


def test_completed_steps_are_not_reexecuted_on_resume(client, make_engine_for, world, sf):
    world.crash_after = "shipment.create"
    run_id = trigger(client, "wf_slow_fulfillment", PAYLOADS["pay_201"]["body"])
    first = make_engine_for()
    with pytest.raises(SimulatedCrash):
        for _ in range(50):
            first.run_once()
            with sf() as s:  # skip the 20 s wait (both the job and the persisted resume_at)
                s.execute(update(Job).values(available_at=utcnow()))
                s.execute(update(Step).where(Step.resume_at.is_not(None)).values(resume_at=utcnow() - timedelta(seconds=1)))
                s.commit()
    with sf() as s:
        s.execute(update(Job).values(lease_expires_at=utcnow() - timedelta(seconds=1), available_at=utcnow()))
        s.commit()
    run = run_until_settled(make_engine_for(), client, run_id)
    assert run["status"] == "succeeded"
    assert [s["node_id"] for s in run["steps"]] == ["confirm", "pack_delay", "create_shipment", "shipped_notice"]
    assert len(world.executed("email.send")) == 2 and len(world.executed("shipment.create")) == 1
    assert "shp_" in run["steps"][3]["input"]["message"]


def test_snapshot_isolated_from_edits_and_republish(client, make_engine_for, world):
    eng = make_engine_for()
    run_id = trigger(client, "wf_expense_approval", PAYLOADS["pay_101"]["body"])
    run_until_settled(eng, client, run_id)
    d = client.get("/workflows/wf_expense_approval", headers=AUTH).json()["definition"]
    d["trigger"]["secret"] = "whsec_expense_774"
    next(n for n in d["nodes"] if n["id"] == "approved_notice")["params"]["message"] = "EDITED"
    assert client.put("/workflows/wf_expense_approval", json=d, headers=AUTH).json()["status"] == "draft"
    assert client.post("/workflows/wf_expense_approval/trigger", json={"input": {}}, headers=AUTH).status_code == 409
    assert client.post("/workflows/wf_expense_approval/publish", headers=AUTH).json()["version"] == 2
    apr = client.get(f"/approvals?run_id={run_id}", headers=AUTH).json()[0]
    client.post(f"/approvals/{apr['id']}/approve", headers=AUTH)
    run = run_until_settled(eng, client, run_id)
    assert run["status"] == "succeeded" and run["workflow_version"] == 1
    assert "was approved after review" in world.executed("email.send")[0]["payload"]["message"]


def test_cancel_semantics(client, make_engine_for):
    eng = make_engine_for()
    queued = trigger(client, "wf_expense_approval", PAYLOADS["pay_102"]["body"])
    assert client.post(f"/runs/{queued}/cancel", headers=AUTH).json()["status"] == "cancelled"
    waiting = trigger(client, "wf_expense_approval", PAYLOADS["pay_101"]["body"])
    run_until_settled(eng, client, waiting)
    assert client.post(f"/runs/{waiting}/cancel", headers=AUTH).json()["status"] == "cancelled"
    assert all(a["run_id"] != waiting for a in client.get("/approvals?status=pending", headers=AUTH).json())
    assert client.post(f"/runs/{waiting}/cancel", headers=AUTH).status_code == 409
    eng.drain()
    assert client.get(f"/runs/{queued}", headers=AUTH).json()["steps"] == []


class GarbageProvider(Provider):
    name = "garbage"

    def complete(self, messages):
        return Completion("I think this is a complaint.", 7, 6, "x")


def test_schema_failure_fails_step_with_both_attempts_traced(client, make_engine_for, world):
    r = client.post("/hooks/wf_support_triage", json=PAYLOADS["pay_001"]["body"], headers=TRIAGE_SECRET)
    run = run_until_settled(make_engine_for(GarbageProvider()), client, r.json()["run_id"])
    assert run["status"] == "failed" and run["error"]["code"] == "ai_schema_validation_failed"
    step = run["steps"][0]
    assert len(step["meta"]["ai"]["schema_attempts"]) == 2
    assert step["tokens"] == {"prompt": 14, "completion": 12, "total": 26}
    assert world.ledger == []
