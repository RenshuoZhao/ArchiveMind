"""Short-lived single-use HMAC-SHA256 delegated session tokens for shared HTTP MCP transport."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from uuid import uuid4

MCP_DELEGATION_HEADER = "X-Archive-Delegation-Token"
_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,256}$")
_DEV_FALLBACK_KEY = "archivemind-local-dev-mcp-delegation"
_logger = logging.getLogger(__name__)
_warned_fallback = False
_REPLAY_LOCK = threading.Lock()
_SPENT_JTIS: dict[str, float] = {}
_MAX_REPLAY_CACHE = 10_000


def validate_session_cookie(session_cookie: str) -> str:
    if not isinstance(session_cookie, str) or not _SESSION_RE.fullmatch(session_cookie):
        raise ValueError("invalid business session")
    return session_cookie


def _secret_bytes(secret: str | bytes | None = None) -> bytes:
    global _warned_fallback
    if isinstance(secret, bytes) and secret:
        return secret
    if isinstance(secret, str) and secret:
        return secret.encode("utf-8")
    env_secret = (os.getenv("ARCHIVE_MCP_DELEGATION_SECRET") or os.getenv("AUTH_SECRET") or "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    if os.getenv("ARCHIVE_MCP_REQUIRE_SECRET", "").strip().lower() == "true":
        raise ValueError("ARCHIVE_MCP_DELEGATION_SECRET_REQUIRED")
    if not _warned_fallback:
        _warned_fallback = True
        _logger.warning("ARCHIVE_MCP_DELEGATION_SECRET/AUTH_SECRET unset; using loopback development delegation key")
    return _DEV_FALLBACK_KEY.encode("utf-8")


def clear_replay_cache() -> None:
    with _REPLAY_LOCK:
        _SPENT_JTIS.clear()


def _record_jti(jti: str, exp: int, now: float) -> None:
    with _REPLAY_LOCK:
        expired = [k for k, v in _SPENT_JTIS.items() if v < now]
        for k in expired:
            del _SPENT_JTIS[k]
        if jti in _SPENT_JTIS:
            raise ValueError("DELEGATION_TOKEN_REPLAYED")
        if len(_SPENT_JTIS) >= _MAX_REPLAY_CACHE:
            # Evict oldest expiry deterministically
            oldest = min(_SPENT_JTIS.items(), key=lambda kv: kv[1])[0]
            del _SPENT_JTIS[oldest]
        _SPENT_JTIS[jti] = float(exp)


def issue_delegated_token(
    session_cookie: str,
    *,
    ttl_seconds: int = 60,
    secret: str | bytes | None = None,
    now: float | None = None,
) -> str:
    session = validate_session_cookie(session_cookie)
    ttl = max(1, min(int(ttl_seconds), 600))
    ts = int(now if now is not None else time.time())
    payload = {"s": session, "exp": ts + ttl, "jti": uuid4().hex[:16]}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_secret_bytes(secret), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"v1.{body}.{sig}"


def verify_delegated_token(
    token: str,
    *,
    secret: str | bytes | None = None,
    now: float | None = None,
    single_use: bool = False,
) -> str:
    if not isinstance(token, str) or token.count(".") != 2:
        raise ValueError("INVALID_DELEGATION_TOKEN")
    version, body, sig = token.split(".", 2)
    if version != "v1" or not body or not sig:
        raise ValueError("INVALID_DELEGATION_TOKEN")
    expected = hmac.new(_secret_bytes(secret), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError("INVALID_DELEGATION_TOKEN")
    pad = "=" * (-len(body) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + pad).decode("utf-8"))
    except Exception as exc:
        raise ValueError("INVALID_DELEGATION_TOKEN") from exc
    if not isinstance(payload, dict):
        raise ValueError("INVALID_DELEGATION_TOKEN")
    exp = payload.get("exp")
    if not isinstance(exp, int):
        raise ValueError("INVALID_DELEGATION_TOKEN")
    current = now if now is not None else time.time()
    if current > exp:
        raise ValueError("DELEGATION_TOKEN_EXPIRED")
    session = validate_session_cookie(str(payload.get("s") or ""))
    if single_use:
        jti = str(payload.get("jti") or "").strip()
        if not jti:
            raise ValueError("INVALID_DELEGATION_TOKEN")
        _record_jti(jti, exp, current)
    return session
