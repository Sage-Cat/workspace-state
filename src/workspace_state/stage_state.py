"""The one place where a stage's state is derived from its item evidence."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .provider_results import (EvidenceState, PhaseEvidence, ProviderItemResult, RECIPE_AGE_ITEM,
                               displayed_state)

PHASES = ("identity", "content", "placement")


@dataclass(frozen=True)
class StageState:
    real: str  # what was restored; advisory notes never change it
    shown: str  # what the stage shows: an advisory note turns `ready` into `degraded`


def stage_document(document: dict[str, Any] | None, category: str) -> dict[str, Any]:
    stages = document.get("stages") if isinstance(document, dict) else None
    return next((stage for stage in stages or ()
                 if isinstance(stage, dict) and stage.get("id") == category), {})


def stage_verified(stage: dict[str, Any]) -> bool:
    """Whether the stage's evidence shows every item restored (advisory notes aside).

    A stage that is `failed`, `waiting`, `running` or `pending` is not verified
    whatever its items say; `degraded` only adds an advisory note to what is shown.
    """
    if stage.get("state") not in {"ready", "skipped", "degraded"}:
        return False
    values = stage.get("provider_results")
    if isinstance(values, list) and values:
        return stage_state(values, stage.get("provider_error")).real == "ready"
    return stage.get("state") in {"ready", "skipped"} and not stage.get("provider_error")


def evidence_from_dict(value: dict[str, Any]) -> ProviderItemResult:
    """Decode persisted evidence strictly; corrupted records never prove success."""
    phases = []
    for name in PHASES:
        phase = value.get(name)
        if not isinstance(phase, dict):
            raise ValueError("missing provider phase")
        phases.append(PhaseEvidence(EvidenceState(phase["state"]), str(phase.get("detail", ""))))
    attention = value.get("attention", [])
    if not isinstance(attention, list) or any(not isinstance(item, str) for item in attention):
        raise ValueError("invalid provider attention")
    return ProviderItemResult(str(value["provider"]), str(value["item_id"]), *phases,
                              tuple(attention), value.get("created") is True, value.get("reused") is True)


def evidence_state(values: list[dict[str, Any]]) -> str:
    """Compute aggregate state from phase evidence, never from accepted counts."""
    try:
        items = [evidence_from_dict(value) for value in values]
    except (KeyError, TypeError, ValueError):
        return "failed"
    if not items:
        return "skipped"
    if all(item.success for item in items):
        return "ready"
    return "failed"

def stage_state(values: list[dict[str, Any]], provider_error: object = None) -> StageState:
    """A provider stage's state from its item evidence, ignoring advisory notes."""
    state = evidence_state(values)
    # A transport/launch failure outside the enumerated item evidence cannot
    # be erased by the successful observations for the other items.
    if provider_error:
        state = "failed"
    elif state == "failed" and any(evidence_state([item]) == "ready" for item in values
                                   if item.get("item_id") != RECIPE_AGE_ITEM):
        # Some items failed while others verified: a partly restored category.
        state = "degraded"
    return StageState(state, displayed_state(state, values))


def deferred(stage: dict[str, Any] | None) -> bool:
    """A stage that startup left `waiting` for the cloud drives has no results yet."""
    return bool(stage) and stage.get("state") == "waiting" and not stage.get("provider_results")


def not_failed(stage: dict[str, Any] | None) -> bool:
    """Nothing is deferred: a missing stage is nothing to do, a failed one stays failed."""
    return not stage or stage.get("state") != "failed"
