"""Provider evidence and placement semantics, independent of app transports/HUD."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable

from .util import CommandError

# Advisory attention informs the user but never means an item was left
# unrestored. One rule serves every consumer (item success, stage state, restore
# markers, HUD counters): an item's success and a category's real state ignore
# advisory text, and a category that is otherwise ready is shown as degraded.
ADVISORY_PREFIX = 'Advisory: '
RECIPE_AGE_ITEM = 'recipe-age'


def blocking_attention(attention: Iterable[Any]) -> tuple[str, ...]:
    """The attention that is a real problem, without advisory notes."""
    return tuple(text for text in attention or ()
                 if not (isinstance(text, str) and text.startswith(ADVISORY_PREFIX)))


def has_advisory(item: dict[str, Any]) -> bool:
    """A persisted item that carries an advisory note."""
    return any(isinstance(text, str) and text.startswith(ADVISORY_PREFIX)
               for text in item.get('attention') or ())


def displayed_state(real_state: str, items: Iterable[dict[str, Any]]) -> str:
    """The stage state shown for a real state: advisory notes only add `degraded`."""
    if real_state == 'ready' and any(has_advisory(item) for item in items):
        return 'degraded'
    return real_state


class EvidenceState(str, Enum):
    UNKNOWN = 'unknown'
    VERIFIED = 'verified'
    FAILED = 'failed'
    SKIPPED = 'skipped'


@dataclass(frozen=True)
class PhaseEvidence:
    state: EvidenceState = EvidenceState.UNKNOWN
    detail: str = ''

    def to_dict(self) -> dict[str, Any]:
        return {'state': self.state.value, 'detail': self.detail}


@dataclass(frozen=True)
class ProviderItemResult:
    provider: str
    item_id: str
    identity: PhaseEvidence = field(default_factory=PhaseEvidence)
    content: PhaseEvidence = field(default_factory=PhaseEvidence)
    placement: PhaseEvidence = field(default_factory=PhaseEvidence)
    attention: tuple[str, ...] = ()
    created: bool = False
    reused: bool = False

    @property
    def success(self) -> bool:
        return not blocking_attention(self.attention) and all(phase.state in {EvidenceState.VERIFIED, EvidenceState.SKIPPED}
                                         for phase in (self.identity, self.content, self.placement))

    def to_dict(self) -> dict[str, Any]:
        return {'provider': self.provider, 'item_id': self.item_id,
                'identity': self.identity.to_dict(), 'content': self.content.to_dict(),
                'placement': self.placement.to_dict(), 'attention': list(self.attention),
                'created': self.created, 'reused': self.reused,
                'success': self.success}


class ProviderCount(int):
    """Compatible with existing integer-returning providers, with item evidence."""
    def __new__(cls, value: int, results: Iterable[ProviderItemResult] = ()):
        instance = super().__new__(cls, value)
        instance.results = tuple(results)
        return instance


class ProviderRestoreError(CommandError):
    def __init__(self, message: str, results: Iterable[ProviderItemResult] = ()):
        super().__init__(message)
        self.results = tuple(results)


class ProviderEffectNotStarted(ProviderRestoreError):
    """A provider positively refused before making a desktop change."""
