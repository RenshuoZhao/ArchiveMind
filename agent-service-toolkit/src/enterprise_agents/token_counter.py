"""Pluggable token counter for context budgets.

Strict by design: the default backend is a real tokenizer, and a missing local
encoding cache is an error, not a silent fallback to byte length. The byte proxy
remains available only when explicitly selected.

Environment:
* `ENTERPRISE_TOKENIZER`: `tiktoken` (default) or `byte_proxy`.
* `ENTERPRISE_TOKENIZER_ENCODING`: `cl100k_base` (default) or `o200k_base`.
* `ENTERPRISE_TOKENIZER_CACHE_DIR`: local cache directory; defaults to
  `<repo>/.tiktoken_cache`. `TIKTOKEN_CACHE_DIR`, when set, takes precedence.

The counts are an estimate for chat budgeting, not a provider billing claim:
DeepSeek does not publish a tiktoken encoding, so `tiktoken:cl100k_base` is an
approximation of the target model's tokenizer.
"""
from __future__ import annotations

import hashlib
import os
from functools import lru_cache
from pathlib import Path

BACKEND_ENV = "ENTERPRISE_TOKENIZER"
ENCODING_ENV = "ENTERPRISE_TOKENIZER_ENCODING"
CACHE_DIR_ENV = "ENTERPRISE_TOKENIZER_CACHE_DIR"
DEFAULT_BACKEND = "tiktoken"
DEFAULT_ENCODING = "cl100k_base"
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[2] / ".tiktoken_cache"

_ENCODING_BLOBS = {
    "cl100k_base": "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken",
    "o200k_base": "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken",
}


class TokenizerUnavailable(RuntimeError):
    """Raised when the configured tokenizer cannot be loaded offline."""


class TokenCounter:
    name = "base"

    def count(self, text: str) -> int:
        raise NotImplementedError


class ByteProxyCounter(TokenCounter):
    """Explicit fallback: UTF-8 byte length, never selected automatically."""

    name = "utf8_byte_proxy"

    def count(self, text: str) -> int:
        return len(str(text).encode("utf-8"))


class TiktokenCounter(TokenCounter):
    def __init__(self, encoding_name: str):
        if encoding_name not in _ENCODING_BLOBS:
            raise TokenizerUnavailable(
                f"unsupported tiktoken encoding {encoding_name!r}; "
                f"supported: {sorted(_ENCODING_BLOBS)}")
        self.encoding_name = encoding_name
        self.name = f"tiktoken:{encoding_name}"
        cache_dir = Path(os.getenv("TIKTOKEN_CACHE_DIR")
                         or os.getenv(CACHE_DIR_ENV)
                         or DEFAULT_CACHE_DIR)
        cache_key = hashlib.sha1(_ENCODING_BLOBS[encoding_name].encode("utf-8")).hexdigest()
        cache_file = cache_dir / cache_key
        if not cache_file.is_file():
            raise TokenizerUnavailable(
                f"tokenizer cache missing: {cache_file}. Populate it once, then rerun:\n"
                f"  TIKTOKEN_CACHE_DIR=\"{cache_dir}\" python -c "
                f"\"import tiktoken; tiktoken.get_encoding('{encoding_name}')\"")
        os.environ.setdefault("TIKTOKEN_CACHE_DIR", str(cache_dir))
        try:
            import tiktoken
            self._encoding = tiktoken.get_encoding(encoding_name)
        except Exception as exc:
            raise TokenizerUnavailable(
                f"cannot load tiktoken:{encoding_name} from {cache_file}: {exc}") from exc

    def count(self, text: str) -> int:
        return len(self._encoding.encode(str(text), disallowed_special=()))


@lru_cache(maxsize=1)
def configured_counter() -> TokenCounter:
    backend = os.getenv(BACKEND_ENV, DEFAULT_BACKEND).strip().lower()
    if backend in ("", "auto", "tiktoken"):
        return TiktokenCounter(os.getenv(ENCODING_ENV, DEFAULT_ENCODING).strip())
    if backend == "byte_proxy":
        return ByteProxyCounter()
    raise TokenizerUnavailable(
        f"unknown {BACKEND_ENV}={backend!r}; use 'tiktoken' or 'byte_proxy'")


def reset() -> None:
    """Clear the cached backend, for tests that switch environment variables."""
    configured_counter.cache_clear()


def count(text: str) -> int:
    return configured_counter().count(text)


def counter_name() -> str:
    return configured_counter().name
