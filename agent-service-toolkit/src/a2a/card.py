"""Agent card: the only thing a peer is allowed to learn before it delegates.

Discovery is deliberately the first step, not an optimisation. A coordinator that calls a
role it never discovered is trusting a hard-coded URL and a guess about capabilities; the
card is what makes "this process can answer employment-history questions" a claim the
caller can check instead of assume.

`parse_card` validates a *remote* card. It accepts unknown top-level keys (a peer may be
newer than us) but rejects the shapes we would otherwise act on: a missing skill list, a
skill without an id, a non-boolean capability. A card that fails validation is a discovery
failure, never a partially-trusted peer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from a2a.protocol import PROTOCOL_VERSION

MAX_SKILLS = 20
MAX_NAME = 100
MAX_DESCRIPTION = 1000


class CardError(ValueError):
    """A remote card that cannot be trusted as a capability declaration."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Skill:
    id: str
    name: str
    description: str
    tags: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "description": self.description, "tags": list(self.tags)}


@dataclass(frozen=True)
class AgentCard:
    name: str
    description: str
    url: str
    skills: tuple[Skill, ...]
    version: str = "0.1.0"
    protocol_version: str = PROTOCOL_VERSION
    capabilities: Mapping[str, bool] = field(default_factory=lambda: {"streaming": False, "pushNotifications": False})

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "url": self.url,
                "version": self.version, "protocolVersion": self.protocol_version,
                "capabilities": dict(self.capabilities),
                "defaultInputModes": ["text/plain"], "defaultOutputModes": ["application/json"],
                "skills": [s.as_dict() for s in self.skills]}

    @property
    def skill_ids(self) -> frozenset[str]:
        return frozenset(s.id for s in self.skills)


def _text(payload: Mapping[str, Any], key: str, limit: int, code: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise CardError(code)
    return value.strip()


def parse_card(payload: Any) -> AgentCard:
    """Validate a discovered card. Unknown keys are ignored; known keys are type-checked."""
    if not isinstance(payload, Mapping):
        raise CardError("CARD_NOT_OBJECT")
    name = _text(payload, "name", MAX_NAME, "CARD_NAME_INVALID")
    description = _text(payload, "description", MAX_DESCRIPTION, "CARD_DESCRIPTION_INVALID")
    url = _text(payload, "url", 300, "CARD_URL_INVALID")
    if not url.startswith(("http://", "https://")):
        raise CardError("CARD_URL_INVALID")
    version = _text(payload, "version", 40, "CARD_VERSION_INVALID")
    protocol_version = _text(payload, "protocolVersion", 40, "CARD_PROTOCOL_INVALID")

    raw_skills = payload.get("skills")
    if not isinstance(raw_skills, list) or not 1 <= len(raw_skills) <= MAX_SKILLS:
        raise CardError("CARD_SKILLS_INVALID")
    skills: list[Skill] = []
    for item in raw_skills:
        if not isinstance(item, Mapping):
            raise CardError("CARD_SKILLS_INVALID")
        tags = item.get("tags") or []
        if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
            raise CardError("CARD_SKILLS_INVALID")
        skills.append(Skill(_text(item, "id", 60, "CARD_SKILLS_INVALID"),
                            _text(item, "name", MAX_NAME, "CARD_SKILLS_INVALID"),
                            _text(item, "description", MAX_DESCRIPTION, "CARD_SKILLS_INVALID"),
                            tuple(tags[:10])))
    if len({s.id for s in skills}) != len(skills):
        raise CardError("CARD_SKILLS_INVALID")

    capabilities = payload.get("capabilities") or {}
    if not isinstance(capabilities, Mapping) or any(type(v) is not bool for v in capabilities.values()):
        raise CardError("CARD_CAPABILITIES_INVALID")
    return AgentCard(name=name, description=description, url=url, skills=tuple(skills), version=version,
                     protocol_version=protocol_version,
                     capabilities={k: v for k, v in capabilities.items() if isinstance(k, str)})
