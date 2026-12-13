"""Node catalog loading and publish-time validation of workflow definitions."""

import json
from functools import lru_cache
from pathlib import Path

from app import config


class ValidationError(Exception):
    """Raised for an invalid workflow definition. Carries a machine-readable code."""

    def __init__(self, message: str, code: str, details: list | None = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details or []


@lru_cache(maxsize=1)
def load_catalog(path: str | None = None) -> dict:
    p = Path(path) if path else config.DATA_DIR / "node_catalog.json"
    raw = json.loads(p.read_text(encoding="utf-8"))
    return {
        "nodes": {n["type"]: n for n in raw["nodes"]},
        "triggers": {t["type"]: t for t in raw["triggers"]},
    }


def node_spec(node_type: str) -> dict | None:
    return load_catalog()["nodes"].get(node_type)


def is_side_effect(node: dict) -> bool:
    spec = node_spec(node["type"]) or {}
    if node["type"] == "http_request":
        # Only mutating requests are side effects (GET is a read).
        return str(node.get("params", {}).get("method", "GET")).upper() != "GET"
    return bool(spec.get("side_effect"))


def requires_approval(node_type: str) -> bool:
    return bool((node_spec(node_type) or {}).get("requires_approval"))


_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
}


def check_shape(defn: dict) -> None:
    """Minimal structural check applied on create/update (drafts may be incomplete
    semantically, but they must be JSON objects in the seed shape)."""
    if not isinstance(defn, dict):
        raise ValidationError("Workflow definition must be a JSON object", "invalid_definition")
    wid = defn.get("id")
    if not isinstance(wid, str) or not wid.strip():
        raise ValidationError("Workflow definition requires a non-empty string 'id'", "missing_id")
    if not isinstance(defn.get("nodes"), list):
        raise ValidationError("Workflow definition requires a 'nodes' array", "missing_nodes")


def validate_definition(defn: dict) -> list[str]:
    """Full publish-time validation. Raises ValidationError on the first class of
    problem found (with every instance listed in details). Returns warnings."""
    check_shape(defn)
    catalog = load_catalog()
    nodes = defn["nodes"]

    # trigger
    trigger = defn.get("trigger")
    if not isinstance(trigger, dict) or trigger.get("type") not in catalog["triggers"]:
        raise ValidationError(
            f"Trigger type {trigger.get('type') if isinstance(trigger, dict) else trigger!r} is not in the catalog "
            f"(allowed: {', '.join(catalog['triggers'])})",
            "invalid_trigger",
        )
    for key, spec in catalog["triggers"][trigger["type"]].get("config", {}).items():
        if spec.get("required") and not trigger.get(key):
            raise ValidationError(f"Trigger '{trigger['type']}' requires '{key}'", "invalid_trigger")

    # limits
    limits = defn.get("limits") or {}
    max_steps = limits.get("max_steps")
    if not isinstance(max_steps, int) or isinstance(max_steps, bool) or max_steps < 1:
        raise ValidationError("limits.max_steps must be a positive integer", "invalid_limits")

    if not nodes:
        raise ValidationError("Workflow must contain at least one node", "empty_workflow")

    # node ids
    ids = []
    for i, node in enumerate(nodes):
        if not isinstance(node, dict) or not isinstance(node.get("id"), str) or not node["id"]:
            raise ValidationError(f"Node at index {i} must be an object with a string 'id'", "invalid_node")
        ids.append(node["id"])
    dupes = sorted({x for x in ids if ids.count(x) > 1})
    if dupes:
        raise ValidationError(f"Duplicate node id(s): {', '.join(dupes)}", "duplicate_node_id", dupes)
    id_set = set(ids)

    # types
    unknown = [(n["id"], n.get("type")) for n in nodes if n.get("type") not in catalog["nodes"]]
    if unknown:
        nid, ntype = unknown[0]
        raise ValidationError(
            f"Node '{nid}' has unknown type '{ntype}'", "invalid_node_type",
            [{"node_id": a, "type": b} for a, b in unknown],
        )

    # params
    problems = []
    for node in nodes:
        spec = catalog["nodes"][node["type"]]
        params = node.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            problems.append(("invalid_param", f"Node '{node['id']}' params must be an object"))
            continue
        for pname, pspec in spec["params"].items():
            if pspec.get("required") and (pname not in params or params[pname] in (None, "")):
                problems.append(("missing_param", f"Node '{node['id']}' ({node['type']}) is missing required param '{pname}'"))
                continue
            if pname not in params:
                continue
            value = params[pname]
            is_template = isinstance(value, str) and "{{" in value
            check = _TYPE_CHECKS.get(pspec.get("type"))
            if check and not check(value) and not (is_template and pspec.get("templatable")):
                problems.append(("invalid_param", f"Node '{node['id']}' param '{pname}' must be of type {pspec['type']}"))
            elif "enum" in pspec and not is_template and value not in pspec["enum"]:
                problems.append(("invalid_param", f"Node '{node['id']}' param '{pname}' must be one of {pspec['enum']} (got {value!r})"))
        extra = set(params) - set(spec["params"])
        if extra:
            problems.append(("invalid_param", f"Node '{node['id']}' has unknown param(s): {', '.join(sorted(extra))}"))
        if node["type"] == "ai":
            schema = params.get("output_schema")
            if isinstance(schema, dict):
                from jsonschema import Draft202012Validator
                from jsonschema.exceptions import SchemaError

                try:
                    Draft202012Validator.check_schema(schema)
                except SchemaError as e:
                    problems.append(("invalid_param", f"Node '{node['id']}' output_schema is not a valid JSON Schema: {e.message}"))
    if problems:
        # missing_param is the most specific code and is reported first
        problems.sort(key=lambda p: p[0] != "missing_param")
        raise ValidationError(problems[0][1], problems[0][0], [p[1] for p in problems])

    # edges
    if defn.get("entry") not in id_set:
        raise ValidationError(f"Entry '{defn.get('entry')}' does not reference an existing node", "invalid_entry")
    bad_refs = []
    for node in nodes:
        if node["type"] == "condition":
            for edge in ("on_true", "on_false"):
                if edge not in node:
                    bad_refs.append(f"Condition node '{node['id']}' is missing '{edge}'")
                elif node[edge] is not None and node[edge] not in id_set:
                    bad_refs.append(f"Node '{node['id']}' {edge} references nonexistent node '{node[edge]}'")
            if node.get("next") is not None:
                bad_refs.append(f"Condition node '{node['id']}' must use on_true/on_false, not next")
        else:
            nxt = node.get("next")
            if nxt is not None and nxt not in id_set:
                bad_refs.append(f"Node '{node['id']}' next references nonexistent node '{nxt}'")
    if bad_refs:
        raise ValidationError(bad_refs[0], "invalid_reference", bad_refs)

    return gate_warnings(defn)


def successors(node: dict) -> list[str]:
    if node["type"] == "condition":
        return [x for x in (node.get("on_true"), node.get("on_false")) if x]
    return [node["next"]] if node.get("next") else []


def gate_warnings(defn: dict) -> list[str]:
    """Static analysis: is any requires_approval node reachable on a path with no
    approval before it? We only warn (the engine enforces at runtime regardless)."""
    by_id = {n["id"]: n for n in defn["nodes"]}
    warnings, seen = set(), set()
    stack = [(defn["entry"], False)]
    while stack:
        nid, approved = stack.pop()
        if (nid, approved) in seen or nid not in by_id:
            continue
        seen.add((nid, approved))
        node = by_id[nid]
        if requires_approval(node["type"]) and not approved:
            warnings.add(
                f"Node '{nid}' ({node['type']}) requires approval but is reachable without an approval node "
                "before it; the engine will refuse to execute it at runtime."
            )
        now_approved = approved or node["type"] == "approval"
        for s in successors(node):
            stack.append((s, now_approved))
    return sorted(warnings)
