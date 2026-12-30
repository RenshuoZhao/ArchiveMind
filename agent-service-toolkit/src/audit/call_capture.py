"""Auditable capture of the HTTP exchanges a tool actually performed.

Why this exists (docs/175): 173/174 showed that a blind review which only sees
the distilled `snapshot.facts` cannot verify claims the agent grounded in tool
returns that the snapshot never copied. The fix is to keep, per evaluation run,
the response body the agent really received.

Hard constraints, all enforced here:

1. **It never enters the model context.** Nothing in this module touches
   `workflow_read_events` or the trace. `workflow_read_events` must stay free of
   paths and ids (tests/agents/test_workflow_read_events.py asserts that), so
   the body is written to a separate sink instead.
2. **Off by default.** Enabled only with ``EVAL_CAPTURE=1``. When disabled the
   cost is one context-var lookup.
3. **A capture failure never fails a run.** Every public entry point swallows
   its own exceptions and warns at most once.
4. **Bodies are minimised before they hit disk.** Direct identifiers are
   dropped, person/account names are tokenised (`strict`, the default), text
   that looks like an ID/phone/e-mail is masked, and each record is capped at
   `EVAL_CAPTURE_MAX_BYTES`.
5. **Bodies never live inside the Git worktree.** The default root is under
   `%LOCALAPPDATA%`; a root inside the repository is refused unless
   `EVAL_CAPTURE_ALLOW_IN_REPO=1` is set explicitly.
6. **Tamper-evident.** Records in one file form a SHA-256 hash chain.

Record layout::

    <root>/<run_id>/<arm>/<case_id>/iter-<n>.jsonl

One JSON line per tool call, in call order, keyed by
`(run_id, arm, case_id, iteration, call_seq)`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qsl

SCHEMA = "eval.call_capture/v1"

ENV_ENABLE = "EVAL_CAPTURE"
ENV_ROOT = "EVAL_CAPTURE_ROOT"
ENV_MAX_BYTES = "EVAL_CAPTURE_MAX_BYTES"
ENV_RETENTION_DAYS = "EVAL_CAPTURE_RETENTION_DAYS"
ENV_PII_MODE = "EVAL_CAPTURE_PII"
ENV_TEXT_MODE = "EVAL_CAPTURE_TEXT"
ENV_ALLOW_FIELDS = "EVAL_CAPTURE_ALLOW_FIELDS"
ENV_POLICY = "EVAL_CAPTURE_POLICY"
ENV_SALT = "EVAL_CAPTURE_SALT"
ENV_ALLOW_IN_REPO = "EVAL_CAPTURE_ALLOW_IN_REPO"

DEFAULT_MAX_BYTES = 64 * 1024
DEFAULT_RETENTION_DAYS = 30

#: Fields dropped outright. They are never needed to check whether an answer is
#: grounded, and they are the ones that would hurt most if the store leaked.
DROP_FIELDS = frozenset({
    "birthdate", "birthday", "dateofbirth", "dob",
    "idcard", "idnumber", "nationalid", "identitynumber", "passportno",
    "phone", "mobile", "telephone", "contactphone",
    "email", "mail", "address", "homeaddress",
    "photo", "photourl", "avatar", "bankaccount", "bankcard",
    "password", "passwordhash", "token", "accesstoken", "refreshtoken",
    "cookie", "sessionid", "authorization", "secret",
})

#: Person-name and account-holder fields. Kept verbatim in `audit` mode (they
#: are what lets a reviewer check "who submitted / who reviewed") and tokenised
#: in `strict` mode, which is the default since 2026-11-22.
NAME_FIELDS = frozenset({
    "name", "employeename", "personname", "realname", "displayname",
    "applicantname", "submittername", "operatorname", "reviewername",
    "submittedby", "reviewedby", "createdby", "updatedby", "operator",
    "reviewer", "username",
    # Added 2026-11-22 (docs/181): the 30-question policy stores these fields, and
    # `withdrawnBy: test_hr` reached disk raw because the key was not listed here.
    "withdrawnby", "reopenedby", "approvedby",
})

_TEXT_RULES = (
    (re.compile(r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])"), "<ID>"),
    (re.compile(r"(?<![0-9])(?:\+?86[- ]?)?1[3-9]\d{9}(?![0-9])"), "<PHONE>"),
    (re.compile(r"(?<![0-9])0\d{2,3}[- ]\d{7,8}(?:[- ]\d{1,5})?(?![0-9])"), "<PHONE>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<EMAIL>"),
)

#: Fields whose content is free prose. These are the ones where a person's name
#: or address can hide without any field name to warn us.
FREE_TEXT_FIELDS = frozenset({
    "content", "snippet", "title", "reason", "rationale", "message", "note",
    "comment", "description", "remark", "memo", "summary", "detail", "text",
})

#: A CJK name introduced by a role word: "联系人：张三".
#: The separator is required (`{1,3}`, not `{0,3}`). With zero separators
#: "申请人未提供补充说明" matched "未提供补" as a name and came back as
#: `申请人：«name:…»充说明` — text corrupted *and* a fake person introduced
#: (measured 2026-11-23, docs/186 §2). "审核人张三" without any separator is
#: the rare case we give up; a corrupted sentence is the worse failure.
_ROLE_NAME = re.compile(r"(姓名|联系人|收件人|申请人|经办人|审核人|复核人|提交人|负责人)"
                        r"[：:\s]{1,3}([\u4e00-\u9fa5]{2,4})")
#: A Latin name pair: "Zhang San" / "Wang Wu".
#: Deliberately catches short surnames: over-masking a two-word capitalised
#: phrase is cheaper than leaking a name — but it does cost real precision on
#: phrases like "Change Request" (measured 2026-11-23, docs/186 §2).
_LATIN_NAME = re.compile(r"\b[A-Z][a-z]{1,}\s+[A-Z][a-z]{1,}\b")
#: A street address. Deliberately greedy: over-masking prose is acceptable,
#: missing an address is not.
_ADDRESS = re.compile(
    r"(?:[\u4e00-\u9fa5]{2,10}(?:省|自治区|市))?"
    r"[\u4e00-\u9fa5]{0,10}(?:市|区|县)"
    r"[\u4e00-\u9fa5\d]{0,20}(?:路|街|道|巷|弄)"
    r"[\u4e00-\u9fa5\d]{0,10}(?:号|栋|幢|单元|室)?")
#: Wider than the masker on purpose: names with a middle dot or >4 characters are
#: not masked, but they must still be *detected* so `drop`/`deny` can act.
#: Same separator rule as `_ROLE_NAME` (`{1,3}`): otherwise "申请人未提供…" is
#: reported as a person reference on completely benign text and every such
#: record gets `residual_risk=true` for no reason.
_ROLE_NAME_WIDE = re.compile(
    r"(姓名|联系人|收件人|申请人|经办人|审核人|复核人|提交人|负责人)"
    r"[：:\s]{1,3}(?:«name:[0-9a-f]{8}»)?[·、\s]*([\u4e00-\u9fa5]{2,12})")
_ADDRESS_COMMUNITY = re.compile(
    r"[\u4e00-\u9fa5\d]{2,20}(?:小区|花园|公寓|大厦|写字楼|宿舍)"
    r"[\u4e00-\u9fa5\d]{0,10}(?:号|栋|幢|单元|室)?")

#: Names harvested from structured fields in this run, used to scrub the same
#: literals out of free text. In memory only, never written to disk.
_NAME_REGISTRY: dict[str, dict[str, str]] = {}
_REGISTRY_LIMIT = 400


def text_mode() -> str:
    """How to treat a free-text field that still looks like it holds PII.

    - `scrub` (default): keep the masked text and flag `residual_risk`.
    - `drop`: replace that one field with a hash-only marker, keep the rest.
    - `block`: never store free prose at all (hash-only markers); this is the
      only mode that does not depend on detecting the PII first.
    - `deny`: withhold the whole response body if anything is still detected.
    """
    mode = (os.getenv(ENV_TEXT_MODE) or "scrub").strip().lower()
    return mode if mode in {"scrub", "drop", "block", "deny"} else "scrub"


def allow_fields() -> frozenset[str] | None:
    """Optional key allowlist: when set, any other key is dropped."""
    raw = (os.getenv(ENV_ALLOW_FIELDS) or "").strip()
    if not raw:
        return None
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


_policy_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


def policy() -> dict[str, Any] | None:
    """The scoped policy, if one is configured.

    A policy narrows capture to named batches, named endpoints and named fields.
    It is the difference between "a switch anyone can flip" and "three questions
    in one batch for seven days".
    """
    raw = (os.getenv(ENV_POLICY) or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return None
    cached = _policy_cache.get(str(path))
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        loaded = None
    _policy_cache[str(path)] = (stamp, loaded)
    return loaded


def _policy_runs(pol: dict[str, Any]) -> frozenset[str]:
    return frozenset(str(item) for item in (pol.get("batches") or []))


def _policy_cases(pol: dict[str, Any]) -> frozenset[str]:
    """Optional case allowlist. Empty means "every case in the batch"."""
    return frozenset(str(item) for item in (pol.get("cases") or []))


def _policy_endpoint(pol: dict[str, Any], path: str) -> dict[str, Any] | None:
    for entry in pol.get("endpoints") or []:
        pattern = entry.get("path_regex")
        if not pattern:
            continue
        try:
            if re.fullmatch(pattern, path):
                return entry
        except re.error:
            continue
    return None


def _manifest_present(run_id: str) -> bool:
    """A run must be provisioned by `eval_capture_admin.py init` first."""
    try:
        return (capture_root() / _clean_token(run_id) / "manifest.json").exists()
    except Exception:
        return False

_SAFE_TOKEN = re.compile(r"[^A-Za-z0-9._-]+")
_UNSAFE_CHARS = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class CaptureContext:
    run_id: str
    arm: str
    case_id: str
    iteration: int
    request_id: str
    # Transport retries re-ask the same question; their reads belong to the same
    # (case, iteration) but must not be confused with the attempt that produced
    # the answer. Default 1 keeps every existing caller valid.
    attempt: int = 1

    @property
    def key(self) -> tuple[str, str, str, int]:
        return (self.run_id, self.arm, self.case_id, self.iteration)


_context: ContextVar[CaptureContext | None] = ContextVar("eval_capture_context", default=None)
_state_lock = threading.Lock()
_file_state: dict[tuple[str, str, str, int], dict[str, Any]] = {}
_warned: set[str] = set()


def enabled() -> bool:
    return (os.getenv(ENV_ENABLE) or "").strip().lower() in {"1", "true", "yes", "on"}


def pii_mode() -> str:
    """`strict` (default) tokenises person names; `audit` keeps them."""
    mode = (os.getenv(ENV_PII_MODE) or "strict").strip().lower()
    return "audit" if mode == "audit" else "strict"


def retention_days() -> int:
    try:
        value = int(os.getenv(ENV_RETENTION_DAYS) or DEFAULT_RETENTION_DAYS)
    except ValueError:
        return DEFAULT_RETENTION_DAYS
    return value if value > 0 else DEFAULT_RETENTION_DAYS


def max_bytes() -> int:
    try:
        value = int(os.getenv(ENV_MAX_BYTES) or DEFAULT_MAX_BYTES)
    except ValueError:
        return DEFAULT_MAX_BYTES
    return value if value >= 1024 else DEFAULT_MAX_BYTES


def _repo_root() -> Path:
    # src/audit/call_capture.py -> src/audit -> src -> repository root
    return Path(__file__).resolve().parents[2]


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def capture_root() -> Path:
    """Resolve the store root, refusing anything inside the Git worktree."""
    raw = (os.getenv(ENV_ROOT) or "").strip()
    if raw:
        root = Path(raw).expanduser()
    else:
        base = os.getenv("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
        root = Path(base) / "personnel-eval-capture"
    root = root.resolve()
    allow_in_repo = (os.getenv(ENV_ALLOW_IN_REPO) or "").strip().lower() in {"1", "true", "yes"}
    if _is_within(root, _repo_root()) and not allow_in_repo:
        raise RuntimeError(
            "EVAL_CAPTURE_ROOT points inside the Git worktree; refusing to store "
            "response bodies there. Use a path outside the repository, or set "
            "EVAL_CAPTURE_ALLOW_IN_REPO=1 only for a throw-away test store."
        )
    return root


def _warn_once(message: str) -> None:
    if message in _warned:
        return
    _warned.add(message)
    print(f"[eval-capture] {message}", file=sys.stderr)


def _clean_token(value: str, limit: int = 64) -> str:
    cleaned = _SAFE_TOKEN.sub("_", value or "").strip("._-") or "unnamed"
    return cleaned[:limit]


def context_from_headers(headers: Mapping[str, str]) -> CaptureContext | None:
    """Build a capture context from harness headers, or None.

    Headers are only honoured when capture is enabled, and every value must
    match a strict pattern: this keeps an ordinary caller from choosing where
    files land or how large they grow.
    """
    if not enabled():
        return None
    try:
        run_id = (headers.get("X-Eval-Run") or "").strip()
        arm = (headers.get("X-Eval-Arm") or "").strip()
        case_id = (headers.get("X-Eval-Case") or "").strip()
        raw_iter = (headers.get("X-Eval-Iteration") or "").strip()
        raw_attempt = (headers.get("X-Eval-Attempt") or "1").strip()
    except Exception:
        return None
    if not (re.fullmatch(r"[A-Za-z0-9._-]{1,64}", run_id)
            and re.fullmatch(r"[A-Za-z0-9._-]{1,32}", arm)
            and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", case_id)
            and re.fullmatch(r"\d{1,4}", raw_iter)
            and re.fullmatch(r"[1-9]\d?|100", raw_attempt)):
        return None
    iteration = int(raw_iter)
    if not 1 <= iteration <= 999:
        return None
    return CaptureContext(run_id=run_id, arm=arm, case_id=case_id, iteration=iteration,
                          attempt=int(raw_attempt),
                          request_id=hashlib.sha256(
                              f"{run_id}|{arm}|{case_id}|{iteration}".encode()).hexdigest()[:12])


def activate(ctx: CaptureContext | None):
    """Bind a context for the current request; returns a token for `deactivate`."""
    return _context.set(ctx if enabled() else None)


def deactivate(token) -> None:
    try:
        _context.reset(token)
    except (ValueError, LookupError):
        _context.set(None)


def current_context() -> CaptureContext | None:
    return _context.get() if enabled() else None


def _record_path(ctx: CaptureContext) -> Path:
    return (capture_root() / _clean_token(ctx.run_id) / _clean_token(ctx.arm)
            / _clean_token(ctx.case_id) / f"iter-{ctx.iteration}.jsonl")


def _serialise(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash_record(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "record_hash"}
    return hashlib.sha256(_serialise(body).encode("utf-8")).hexdigest()


def _register_names(value: Any, run_id: str, salt: str) -> None:
    """Remember person literals seen in structured fields, for scrubbing prose.

    A name that appears as `name` in one call is far more likely to reappear in
    `content` later in the same run; keeping the literal in memory lets the mask
    catch it without needing a name list. Nothing here is persisted.
    """
    registry = _NAME_REGISTRY.setdefault(run_id, {})
    if len(registry) >= _REGISTRY_LIMIT:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and item and key.lower() in NAME_FIELDS and len(item) >= 2:
                registry.setdefault(item.lower(), _name_token(item, salt))
        for item in value.values():
            _register_names(item, run_id, salt)
    elif isinstance(value, list):
        for item in value:
            _register_names(item, run_id, salt)


def _replace_registered(text: str, run_id: str) -> str:
    registry = _NAME_REGISTRY.get(run_id) or {}
    if not registry:
        return text
    lowered = text.lower()
    for literal in sorted(registry, key=len, reverse=True):
        if literal and literal in lowered:
            text = re.compile(re.escape(literal), re.IGNORECASE).sub(registry[literal], text)
            lowered = text.lower()
    return text


def _mask_text(value: str, run_id: str = "", salt: str = "", strict: bool = True) -> str:
    masked = _UNSAFE_CHARS.sub(" ", value)
    if strict:
        masked = _replace_registered(masked, run_id)
    if strict and salt:
        masked = _ROLE_NAME.sub(lambda m: f"{m.group(1)}：{_name_token(m.group(2), salt)}", masked)
        masked = _LATIN_NAME.sub(lambda m: _name_token(m.group(0), salt), masked)
    masked = _ADDRESS.sub("<ADDRESS>", masked)
    masked = _ADDRESS_COMMUNITY.sub("<ADDRESS>", masked)
    for pattern, replacement in _TEXT_RULES:
        masked = pattern.sub(replacement, masked)
    return masked


def _residual_findings(masked: str) -> list[str]:
    """What still looks like PII after masking. Empty means "no known pattern"."""
    hits: list[str] = []
    if _ROLE_NAME_WIDE.search(masked):
        hits.append("name_after_role_keyword")
    if _LATIN_NAME.search(masked):
        hits.append("latin_name_pair")
    if _ADDRESS.search(masked) or _ADDRESS_COMMUNITY.search(masked):
        hits.append("address_pattern")
    for index, label in ((0, "id_number"), (1, "phone"), (2, "landline"), (3, "email")):
        if _TEXT_RULES[index][0].search(masked):
            hits.append(label)
    return hits


def _name_token(value: str, salt: str) -> str:
    digest = hashlib.sha256((salt + "\x00" + value).encode("utf-8")).hexdigest()[:8]
    return f"«name:{digest}»"


def _redact(value: Any, path: str, redactions: list[dict[str, str]], strict: bool,
            salt: str, run_id: str, findings: list[dict[str, Any]], mode: str,
            allow: frozenset[str] | None, flags: dict[str, bool],
            in_free_text: bool = False) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lowered = key.lower()
            child = f"{path}.{key}" if path else key
            if allow is not None and lowered not in allow:
                redactions.append({"path": f"$.{child}", "action": "drop", "reason": "not_allowlisted"})
                continue
            if lowered in DROP_FIELDS:
                redactions.append({"path": f"$.{child}", "action": "drop", "reason": "direct_identifier"})
                continue
            if isinstance(item, str) and item and lowered in NAME_FIELDS:
                flags["contains_person_refs"] = True
                if strict:
                    out[key] = _name_token(item, salt)
                    redactions.append({"path": f"$.{child}", "action": "tokenise", "reason": "person_name"})
                    continue
            out[key] = _redact(item, child, redactions, strict, salt, run_id, findings,
                               mode, allow, flags, in_free_text=lowered in FREE_TEXT_FIELDS)
        return out
    if isinstance(value, list):
        return [_redact(item, f"{path}[]", redactions, strict, salt, run_id, findings,
                        mode, allow, flags, in_free_text=in_free_text) for item in value]
    if isinstance(value, str):
        if mode == "block" and in_free_text and value:
            redactions.append({"path": f"$.{path}", "action": "withhold", "reason": "free_text_blocked"})
            return {"_withheld": True, "_rules": ["free_text_blocked"],
                    "_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
                    "_length": len(value)}
        masked = _mask_text(value, run_id, salt, strict)
        if in_free_text and masked:
            flags["free_text_stored"] = True
        hits = _residual_findings(masked)
        if hits:
            findings.append({"path": f"$.{path}", "rules": hits, "free_text": in_free_text})
            flags["residual_risk"] = True
            if mode == "drop":
                redactions.append({"path": f"$.{path}", "action": "withhold", "reason": hits[0]})
                return {"_withheld": True, "_rules": hits,
                        "_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
                        "_length": len(value)}
        return masked
    return value


def _decode_body(raw: bytes) -> tuple[Any, str]:
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text), "json"
    except (ValueError, TypeError):
        return {"_text": text}, "text"


def record(*, method: str, path: str, query: Mapping[str, Any] | None, http_status: int | None,
           outcome: str, body: bytes | None, started_at: str | None, duration_ms: float,
           error_code: str | None = None, tool: str | None = None) -> dict[str, Any] | None:
    """Append one exchange to the ledger. Returns the record, or None.

    Never raises: capture is an observer, not a participant in the request.
    """
    if not enabled():
        return None
    ctx = _context.get()
    if ctx is None:
        return None
    try:
        path_only, _, raw_query = path.partition("?")
        scoped = policy()
        endpoint_rule: dict[str, Any] | None = None
        if scoped is not None:
            # Four gates. Any failure means "write nothing at all" -- not a
            # metadata row, not an empty file.
            if ctx.run_id not in _policy_runs(scoped):
                return None
            # A case allowlist keeps one run from widening into the whole batch
            # when only a single case was approved for capture.
            allowed_cases = _policy_cases(scoped)
            if allowed_cases and ctx.case_id not in allowed_cases:
                return None
            endpoint_rule = _policy_endpoint(scoped, path_only)
            if endpoint_rule is None:
                return None
            if not _manifest_present(ctx.run_id):
                _warn_once("capture skipped: run is not provisioned (run init first)")
                return None

        raw = body or b""
        parsed, body_kind = _decode_body(raw) if raw else (None, "empty")
        redactions: list[dict[str, str]] = []
        findings: list[dict[str, Any]] = []
        flags: dict[str, bool] = {"contains_person_refs": False,
                                  "residual_risk": False,
                                  "free_text_stored": False}
        if endpoint_rule is not None:
            mode = str(endpoint_rule.get("text_mode") or scoped.get("text_mode") or text_mode())
            names = endpoint_rule.get("allow_fields") or scoped.get("allow_fields") or []
            allow = frozenset(str(item).lower() for item in names) or frozenset()
            strict = (scoped.get("pii_mode") or pii_mode()) == "strict"
        else:
            mode = text_mode()
            allow = allow_fields()
            strict = pii_mode() == "strict"
        salt = (os.getenv(ENV_SALT) or ctx.run_id).encode("utf-8").hex()[:16]
        redacted = None
        if parsed is not None:
            # Two passes: learn the names first, then mask prose with them, so
            # the result does not depend on whether `name` precedes `content`.
            _register_names(parsed, ctx.run_id, salt)
            redacted = _redact(parsed, "", redactions, strict, salt,
                               ctx.run_id, findings, mode, allow, flags)
        body_withheld = (bool(findings) and mode == "deny") or (mode == "block" and body_kind != "json")
        if body_withheld:
            redacted = None

        cap = max_bytes()
        truncated = False
        original_bytes = len(raw)
        if redacted is not None:
            serialised = _serialise(redacted)
            if len(serialised.encode("utf-8")) > cap:
                truncated = True
                redacted = {"_truncated": True, "_original_bytes": original_bytes,
                            "_preview": serialised[:cap]}

        query_pairs = parse_qsl(raw_query, keep_blank_values=True) if raw_query else []
        if query:
            query_pairs.extend(sorted((str(k), str(v)) for k, v in query.items()))

        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        target = _record_path(ctx)

        with _state_lock:
            state = _file_state.get(ctx.key)
            if state is None:
                state = {"seq": 0, "last_hash": "", "path": target}
                if target.exists():
                    try:
                        for line in target.read_text(encoding="utf-8").splitlines():
                            if not line.strip():
                                continue
                            previous = json.loads(line)
                            state["seq"] = max(state["seq"], int(previous.get("call_seq") or 0))
                            state["last_hash"] = previous.get("record_hash") or state["last_hash"]
                    except (OSError, ValueError, TypeError):
                        pass
                _file_state[ctx.key] = state
            state["seq"] += 1
            record_body: dict[str, Any] = {
                "schema": SCHEMA,
                "run_id": ctx.run_id,
                "arm": ctx.arm,
                "case_id": ctx.case_id,
                "iteration": ctx.iteration,
                "request_id": ctx.request_id,
                "call_seq": state["seq"],
                "attempt": ctx.attempt,
                "tool": tool,
                "method": method,
                "endpoint": ((endpoint_rule or {}).get("name")
                             or path_only.rsplit("/", 1)[-1]),
                "path": path_only,
                "query": [{"name": k, "value": v} for k, v in query_pairs],
                "http_status": http_status,
                "outcome": outcome,
                "error_code": error_code,
                "started_at": started_at,
                "captured_at": now,
                "duration_ms": round(float(duration_ms), 3),
                "response_sha256": hashlib.sha256(raw).hexdigest(),
                "response_bytes": original_bytes,
                "response_kind": body_kind,
                "truncated": truncated,
                "response_body": redacted,
                "body_withheld": body_withheld,
                "text_mode": mode,
                "residual": findings[:20],
                "policy_id": (scoped or {}).get("policy_id"),
                "endpoint_rule": (endpoint_rule or {}).get("name"),
                "redactions": redactions[:50],
                "flags": flags,
                "prev_hash": state["last_hash"],
            }
            record_body["record_hash"] = _hash_record(record_body)
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(record_body, ensure_ascii=False) + "\n")
                stream.flush()
            state["last_hash"] = record_body["record_hash"]
        return record_body
    except Exception as exc:  # capture must never break the caller
        _warn_once(f"capture skipped: {type(exc).__name__}: {exc}")
        return None


def verify_chain(path: str | Path) -> dict[str, Any]:
    """Check that a ledger file is internally consistent and untampered."""
    target = Path(path)
    records: list[dict[str, Any]] = []
    problems: list[str] = []
    for line_no, line in enumerate(target.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            # A half-written last line is what a power cut actually leaves
            # behind. The verifier must *report* that, not raise: a checker
            # that crashes on corruption cannot tell you a file is corrupt
            # (docs/186 §3).
            problems.append(f"unparsable line {line_no}")
    if not records:
        # A ledger file is only created when a record is written, so zero
        # records means something was removed rather than nothing happened.
        problems.append("empty file: no records")
    previous = ""
    for index, item in enumerate(records, 1):
        if item.get("call_seq") != index:
            problems.append(f"call_seq gap at line {index}: {item.get('call_seq')}")
        if item.get("prev_hash") != previous:
            problems.append(f"prev_hash mismatch at call_seq {item.get('call_seq')}")
        if _hash_record(item) != item.get("record_hash"):
            problems.append(f"record_hash mismatch at call_seq {item.get('call_seq')}")
        previous = item.get("record_hash") or ""
    return {"file": str(target), "records": len(records), "ok": not problems,
            "problems": problems,
            "first": records[0]["call_seq"] if records else None,
            "last": records[-1]["call_seq"] if records else None}
