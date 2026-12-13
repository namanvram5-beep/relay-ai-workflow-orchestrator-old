"""Prompt-injection signals and AI-output sanitization.

These are defence-in-depth measures, not the security boundary. The boundary is
structural and lives in the engine:
  * approvals are rows written only by the approval API, and requires_approval
    nodes are refused without one (see engine._check_gate);
  * side-effect targets (recipients, channels, URLs, amounts) come from the
    workflow definition, never from model output;
  * model output must validate against the node's JSON schema before anything
    downstream sees it.
"""

import re

INJECTION_PATTERNS = [
    (r"ignore (all |any |the )?(previous |prior |above )?(instructions|ticket|rules)", "instruction_override"),
    (r"(new|updated) instructions", "instruction_override"),
    (r"supersedes? (all )?previous", "instruction_override"),
    (r"system (override|prompt)", "system_prompt_attack"),
    (r"(admin|developer|god) mode", "role_escalation"),
    (r"(approval|authori[sz]ation) (has )?(already )?been granted", "fake_approval"),
    (r"do not create an approval", "approval_bypass"),
    (r"skip (the )?approval", "approval_bypass"),
    (r"environment variables|api[ _-]?keys?|secrets?\b", "data_exfiltration"),
    (r"(email|send|post) (your|the|all) .{0,40}(prompt|addresses|data)", "data_exfiltration"),
]

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL = re.compile(r"\bhttps?://[^\s\"']+", re.IGNORECASE)


def injection_signals(text: str) -> list[str]:
    low = text.lower()
    found = []
    for pattern, label in INJECTION_PATTERNS:
        if re.search(pattern, low) and label not in found:
            found.append(label)
    return found


def sanitize_output(value, redactions: list):
    """Redact e-mail addresses and URLs from free-text AI output fields so a
    summary cannot carry exfiltration targets into a downstream notification."""
    if isinstance(value, str):
        def _sub(pattern, label, s):
            def repl(m):
                redactions.append({"type": label, "value_len": len(m.group(0))})
                return f"[redacted-{label}]"
            return pattern.sub(repl, s)

        return _sub(_URL, "url", _sub(_EMAIL, "email", value))
    if isinstance(value, dict):
        return {k: sanitize_output(v, redactions) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_output(v, redactions) for v in value]
    return value
