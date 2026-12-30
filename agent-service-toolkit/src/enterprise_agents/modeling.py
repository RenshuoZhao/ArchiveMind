"""Bounded provider configuration for business graphs and controlled prompt experiments."""


def _bounded_openai(model):
    from langchain_openai import ChatOpenAI
    if isinstance(model, ChatOpenAI):
        return ChatOpenAI(model=model.model_name, api_key=model.openai_api_key,
                          base_url=model.openai_api_base, timeout=30, max_retries=0,
                          max_tokens=1800, temperature=0, streaming=False)
    return model.bind(max_tokens=1800) if hasattr(model, "bind") else model


def business_model():
    from core import get_model, settings
    from core.gateway import ResilientChatModel
    model = get_model(settings.DEFAULT_MODEL)
    if isinstance(model, ResilientChatModel):
        fb = _bounded_openai(model.fallback) if model.fallback is not None else None
        return ResilientChatModel(
            _bounded_openai(model.primary),
            fb,
            breaker=model.breaker,
            rate_limiter=model.rate_limiter,
            retry_policy=model.retry_policy,
            request_timeout=model.request_timeout,
        )
    if str(settings.DEFAULT_MODEL) == "openai-compatible":
        return _bounded_openai(model)
    return model.bind(max_tokens=1800) if hasattr(model, "bind") else model
