"""Template resolution: {{trigger.body.x}} and {{nodes.<id>.output.y}} path lookups.

No expressions, filters, or arithmetic. An unresolvable path raises TemplateError,
which fails the step (it never silently renders an empty string).
"""

import json
import re
from typing import Any

_TEMPLATE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_MISSING = object()


class TemplateError(Exception):
    pass


def _lookup(context: dict, path: str) -> Any:
    cur: Any = context
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return _MISSING
    return cur


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    return str(value)


def resolve_string(text: str, context: dict) -> Any:
    matches = list(_TEMPLATE.finditer(text))
    if not matches:
        return text

    def value_for(m: re.Match) -> Any:
        path = m.group(1)
        root = path.split(".", 1)[0]
        if root not in ("trigger", "nodes"):
            raise TemplateError(f"Template '{{{{{path}}}}}' must start with 'trigger.' or 'nodes.'")
        v = _lookup(context, path)
        if v is _MISSING:
            if root == "nodes":
                node_id = path.split(".")[1] if "." in path else "?"
                if node_id not in context.get("nodes", {}):
                    raise TemplateError(f"Template '{{{{{path}}}}}' references node '{node_id}', which has not run in this run")
            raise TemplateError(f"Template '{{{{{path}}}}}' could not be resolved")
        return v

    # A string that is exactly one template keeps the raw value's type.
    if len(matches) == 1 and matches[0].span() == (0, len(text)):
        return value_for(matches[0])
    return _TEMPLATE.sub(lambda m: _to_text(value_for(m)), text)


def resolve(value: Any, context: dict) -> Any:
    """Recursively resolve templates in strings, dicts and lists."""
    if isinstance(value, str):
        return resolve_string(value, context)
    if isinstance(value, dict):
        return {k: resolve(v, context) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, context) for v in value]
    return value
