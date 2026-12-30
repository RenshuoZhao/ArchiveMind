"""Small deterministic credential detector. Not a semantic injection detector."""
import hashlib
import json
import re


RULES = (
    ("api_key_prefix", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~-]{20,}")),
    ("assigned_secret", re.compile(r'''(?i)["']?\b(?:api[_-]?key|client_secret|access_token)["']?\s*[:=]\s*["']?[A-Za-z0-9_./+~-]{20,}''')),
    ("session_cookie", re.compile(r"(?i)\bJSESSIONID=[A-Za-z0-9._-]{16,}")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
)


def secret_findings(text):
    found = []
    for rule, pattern in RULES:
        for match in pattern.finditer(text):
            found.append({"rule": rule, "line": text.count("\n", 0, match.start()) + 1,
                "fingerprint": hashlib.sha256(match.group().encode()).hexdigest()[:16]})
    return found  # Never includes secret values or matching source lines.


def has_secrets(value, depth=0):
    if depth > 30:
        return True  # Reject unreasonably nested input rather than bypass the guard.
    if isinstance(value, str):
        if secret_findings(value):
            return True
        candidate = value.strip()
        if candidate.startswith("```") and candidate.endswith("```"):
            candidate = "\n".join(candidate.splitlines()[1:-1])
        if candidate.startswith(("{", "[", '"')):
            try:
                return has_secrets(json.loads(candidate), depth+1)
            except (ValueError, RecursionError):
                pass
        return False
    if isinstance(value, dict):
        # Scan key/value adjacency as well as decoded string leaves.
        from enterprise_agents.store import encode
        return bool(secret_findings(encode(value))) or any(has_secrets(child, depth+1) for child in value.values())
    if isinstance(value, (list, tuple)):
        return any(has_secrets(child, depth+1) for child in value)
    return False


def reject_secrets(value):
    from enterprise_agents.store import LedgerError
    if has_secrets(value):
        raise LedgerError("SENSITIVE_CONTENT_REJECTED", 422)
