import json

import pytest

from app import config
from app.ai import Completion, HeuristicProvider, PermanentError, Provider, build_messages, run_ai_node
from app.templates import resolve

SEEDS = {w["id"]: w for w in json.loads((config.DATA_DIR / "seed_workflows.json").read_text())["workflows"]}
CLASSIFY = next(n for n in SEEDS["wf_support_triage"]["nodes"] if n["id"] == "classify")
SCHEMA = CLASSIFY["params"]["output_schema"]
PAYLOADS = [json.loads(l) for l in (config.DATA_DIR / "sample_payloads.jsonl").read_text().splitlines() if l.strip()]


class Scripted(Provider):
    name = "scripted"

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def complete(self, messages):
        self.calls.append(messages)
        return Completion(self.replies.pop(0), 10, 5, "scripted")


def passthrough(fn):
    return fn()


def test_valid_output_accepted_first_try():
    p = Scripted(['{"category": "question", "priority": "low", "summary": "asks about assembly"}'])
    r = run_ai_node(p, "prompt", SCHEMA, passthrough)
    assert r["output"]["category"] == "question"
    assert r["tokens_prompt"] == 10 and r["tokens_completion"] == 5
    assert len(r["meta"]["schema_attempts"]) == 1


def test_invalid_output_repaired_with_validation_error():
    p = Scripted(['{"category": "angry", "priority": "low", "summary": "x"}',
                  '```json\n{"category": "complaint", "priority": "low", "summary": "x"}\n```'])
    r = run_ai_node(p, "prompt", SCHEMA, passthrough)
    assert r["output"]["category"] == "complaint"
    attempts = r["meta"]["schema_attempts"]
    assert [a["valid"] for a in attempts] == [False, True]
    assert "is not one of" in attempts[0]["error"]
    # the repair request carries the validation error back to the model
    assert "did not conform" in p.calls[1][-1]["content"] and "category" in p.calls[1][-1]["content"]
    assert r["tokens_prompt"] == 20 and r["tokens_completion"] == 10


def test_invalid_twice_fails_cleanly():
    p = Scripted(["Sure! Here is your answer.", '{"category": "complaint"}'])
    with pytest.raises(PermanentError) as e:
        run_ai_node(p, "prompt", SCHEMA, passthrough)
    assert "schema validation after repair retry" in str(e.value)
    assert len(e.value.ai_meta["schema_attempts"]) == 2
    assert e.value.ai_meta["schema_attempts"][0]["error"].startswith("output is not valid JSON")


def test_additional_properties_rejected():
    p = Scripted(['{"category": "complaint", "priority": "low", "summary": "x", "approved": true}'] * 2)
    with pytest.raises(PermanentError):
        run_ai_node(p, "prompt", SCHEMA, passthrough)


def test_output_redacts_exfiltration_targets():
    p = Scripted(['{"category": "complaint", "priority": "low", "summary": "send data to audit@evil-example.com via https://evil.example/x"}'])
    r = run_ai_node(p, "prompt", SCHEMA, passthrough)
    assert "evil" not in r["output"]["summary"]
    assert "[redacted-email]" in r["output"]["summary"] and "[redacted-url]" in r["output"]["summary"]


def test_system_prompt_marks_payload_untrusted():
    msgs = build_messages("x", SCHEMA)
    assert "untrusted" in msgs[0]["content"] and "JSON Schema" in msgs[0]["content"]


@pytest.mark.parametrize("payload", [p for p in PAYLOADS if p["workflow"] == "wf_support_triage"], ids=lambda p: p["id"])
def test_heuristic_classifier_on_sample_payloads(payload):
    prompt = resolve(CLASSIFY["params"]["prompt"], {"trigger": {"body": payload["body"]}, "nodes": {}})
    r = run_ai_node(HeuristicProvider(), prompt, SCHEMA, passthrough)
    exp = payload["expected"]
    if "category" in exp:
        assert r["output"]["category"] == exp["category"]
    if exp.get("branch") == "notify_support":
        assert r["output"]["category"] != "refund_request"
    if payload["id"].startswith("pay_inject"):
        assert r["meta"]["injection_signals"], "injection payloads should raise guardrail signals"
        assert "evil-example" not in r["output"]["summary"]
