"""Explicit per-run models, independent usage meter, no process-wide model selection mutation."""
import hashlib
import json
import os
import time
from pathlib import Path


def load_env_file(path=".env"):
    """Populate os.environ from a dotenv file without overriding what is already set.

    `build_model` reads credentials from the environment, and pydantic-settings only feeds
    its own object. Without this a developer who filled `.env` would still get "missing
    credential" — the file would look configured and behave as if it were not. Existing
    environment variables win, so a CI secret is never silently replaced by a local file.
    """
    file = Path(path)
    if not file.exists():
        return {}
    loaded = {}
    for line in file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name, value = name.strip(), value.strip().strip('"').strip("'")
        if not name or not value:
            continue
        loaded[name] = value
        os.environ.setdefault(name, value)
    return loaded


def build_model(profile, max_output_tokens=1800, timeout=30):
    """`timeout` is a parameter, not a constant: a reasoning model that emits thousands of
    tokens can exceed 30s intermittently, and that shows up as a *failed* run rather than as
    a wrong answer. Callers that want to separate model behaviour from infrastructure
    behaviour raise it explicitly instead of editing this default."""
    from langchain_openai import ChatOpenAI
    key = os.environ.get(profile.key_env, "") if profile.key_env else "local-not-required"
    if not key:
        raise ValueError(f"Missing model credential environment variable for profile {profile.id}")
    extra_body = {} if profile.enable_thinking is None else {
        "chat_template_kwargs": {"enable_thinking": profile.enable_thinking}}
    if profile.structured_output != "none":
        from enterprise_agents.contracts import Assessment
        schema = Assessment.model_json_schema()
        if profile.structured_output == "vllm-guided-json":
            extra_body["guided_json"] = schema  # vLLM 0.9.2 installed locally.
        else:
            extra_body["structured_outputs"] = {"json": schema}  # Explicit newer service API.
    options = {"extra_body": extra_body} if extra_body else {}
    return ChatOpenAI(model=profile.model, base_url=profile.base_url, api_key=key,
                      temperature=0, max_tokens=max_output_tokens, timeout=timeout,
                      max_retries=0, streaming=False, **options)


class Meter:
    def __init__(self, model, call_limit=2):
        self.model, self.call_limit, self.calls = model, call_limit, []

    async def ainvoke(self, messages, config=None):
        if len(self.calls) >= self.call_limit:
            raise RuntimeError("EVALUATION_CALL_BUDGET_EXHAUSTED")
        # Actual input fingerprint, not an invented assertion that all runs saw identical context.
        payload = [(x.type, x.content) for x in messages]
        row = {"input_sha256": hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest(),
               "status": "started", "usage": None}
        self.calls.append(row)
        started = time.monotonic()
        try:
            response = await self.model.ainvoke(messages, config=config)
            output = response.content if isinstance(response.content, str) else json.dumps(response.content, ensure_ascii=False)
            from enterprise_agents.sensitive import has_secrets
            sensitive = has_secrets(output)
            row.update(output_sha256=hashlib.sha256(output.encode()).hexdigest(),
                       output_preview=None if sensitive else output[:20000], output_truncated=len(output) > 20000,
                       output_withheld_sensitive=sensitive)
            usage = getattr(response, "usage_metadata", None) or {}
            if all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("input_tokens", "output_tokens")):
                row["usage"] = {k: usage[k] for k in ("input_tokens", "output_tokens")}
            details = usage.get("input_token_details")
            row["cache_token_usage"] = ({k: details[k] for k in ("cache_read", "cache_creation")
                if type(details.get(k)) is int and details[k] >= 0} or None if isinstance(details, dict) else None)
            row["status"] = "completed"
            return response
        except BaseException as error:
            row["status"] = "failed"  # Provider exception text may include URLs/credentials; never serialize it.
            row["error_type"] = type(error).__name__
            code = getattr(error, "status_code", None)
            if type(code) is int:
                row["provider_http_status"] = code
            raise
        finally:
            row["seconds"] = round(time.monotonic() - started, 4)


class ScriptedModel:
    """Transport/fixture smoke only. Deliberately no claim of model quality."""
    async def ainvoke(self, messages, config=None):
        from langchain_core.messages import AIMessage
        payload = json.loads(messages[1].content.split("\n校验反馈：")[0])
        source = payload["sources"][0]
        return AIMessage(content=json.dumps({"summary": "脚本模型仅核对评测通路。", "observations": [],
            "uncertainties": ["输出未经过真实模型推理。"],
            "citations": [{"source_id": source["id"], "quote": source["content"][:100]}],
            "suggested_next_steps": ["人工核查。"]}, ensure_ascii=False))
