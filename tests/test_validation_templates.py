import copy
import json

import pytest

from app import config
from app.catalog import ValidationError, validate_definition
from app.templates import TemplateError, resolve

SEEDS = {w["id"]: w for w in json.loads((config.DATA_DIR / "seed_workflows.json").read_text())["workflows"]}


def base(nodes, entry="n1"):
    return {"id": "wf_t", "name": "t", "trigger": {"type": "manual"}, "entry": entry,
            "limits": {"max_steps": 5}, "nodes": nodes}


@pytest.mark.parametrize("wid", list(SEEDS))
def test_seed_workflows_are_valid(wid):
    validate_definition(SEEDS[wid])


def test_loops_are_legal():
    assert any(n.get("next") == "check_order" for n in SEEDS["wf_runaway"]["nodes"])
    validate_definition(SEEDS["wf_runaway"])


@pytest.mark.parametrize("node,code,fragment", [
    ({"id": "n1", "type": "teleport", "params": {}, "next": None}, "invalid_node_type", "unknown type 'teleport'"),
    ({"id": "n1", "type": "notify", "params": {"channel": "chat"}, "next": None}, "missing_param", "missing required param 'to'"),
    ({"id": "n1", "type": "delay", "params": {"seconds": 1}, "next": "ghost"}, "invalid_reference", "nonexistent node 'ghost'"),
    ({"id": "n1", "type": "notify", "params": {"channel": "sms", "to": "x", "message": "m"}, "next": None}, "invalid_param", "must be one of"),
])
def test_publish_validation_rejects(node, code, fragment):
    with pytest.raises(ValidationError) as e:
        validate_definition(base([node]))
    assert e.value.code == code
    assert fragment in e.value.message


def test_bad_entry_rejected():
    with pytest.raises(ValidationError) as e:
        validate_definition(base([{"id": "n1", "type": "delay", "params": {"seconds": 1}, "next": None}], entry="nope"))
    assert e.value.code == "invalid_entry"


def test_condition_requires_both_branches():
    with pytest.raises(ValidationError) as e:
        validate_definition(base([{"id": "n1", "type": "condition", "params": {"left": "a", "op": "equals", "right": "b"},
                                   "on_true": None}]))
    assert e.value.code == "invalid_reference"


def test_gate_bypass_by_construction_warns():
    d = copy.deepcopy(SEEDS["wf_support_triage"])
    route = next(n for n in d["nodes"] if n["id"] == "route")
    route["on_true"] = "issue_refund"  # skip the approval node
    warnings = validate_definition(d)
    assert any("issue_refund" in w and "requires approval" in w for w in warnings)
    assert validate_definition(SEEDS["wf_support_triage"]) == []


CTX = {"trigger": {"body": {"amount_usd": 250, "email": "a@b.c", "items": [{"sku": "x"}]}},
       "nodes": {"classify": {"output": {"category": "complaint", "flag": True}}}}


def test_template_whole_string_keeps_type():
    assert resolve("{{trigger.body.amount_usd}}", CTX) == 250
    assert resolve("{{ nodes.classify.output.flag }}", CTX) is True


def test_template_interpolation_and_nesting():
    assert resolve("Expense ${{trigger.body.amount_usd}} from {{trigger.body.email}}", CTX) == "Expense $250 from a@b.c"
    assert resolve({"a": ["{{trigger.body.items.0.sku}}"], "b": 3}, CTX) == {"a": ["x"], "b": 3}


@pytest.mark.parametrize("tpl,fragment", [
    ("{{trigger.body.missing}}", "could not be resolved"),
    ("{{nodes.never_ran.output.x}}", "has not run"),
    ("{{env.SECRET}}", "must start with"),
])
def test_template_unresolvable_fails_loudly(tpl, fragment):
    with pytest.raises(TemplateError) as e:
        resolve(f"x {tpl}", CTX)
    assert fragment in str(e.value)
