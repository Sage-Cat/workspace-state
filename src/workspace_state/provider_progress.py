"""What the older startup shows about the windows of each kind of app."""
from __future__ import annotations

import json
from typing import Any

from . import login_status, operations
from .provider_results import RECIPE_AGE_ITEM, ADVISORY_PREFIX, blocking_attention, has_advisory
from .stage_state import PHASES, evidence_state, stage_state

PROVIDER_STAGES = {"browsers", "social-apps", "file-manager", "vscode", "terminals"}
CATEGORY_STAGES = PROVIDER_STAGES
MAX_REQUESTS = 4
MAX_BUDGET_SECONDS = 1.0


def login_status_document(login: dict[str, Any] | None) -> dict[str, Any] | None:
    """The status document, when it belongs to the startup of `login`."""
    if login is None:
        return None
    try:
        document = json.loads(login_status.status_path().read_text())
        context = operations.OperationContext.from_dict(document.get("operation_context"))
    except (OSError, ValueError, TypeError):
        return None
    if (not isinstance(document, dict) or document.get("mode") != "startup"
            or context.boot_id != login.get("boot_id")
            or document.get("session_id") != login.get("login_generation")
            or document.get("login_key") != login.get("login_key")):
        return None
    return document


def item_needs_attention(item: Any) -> bool:
    """A persisted item with a failed or unknown phase, or explicit attention."""
    return isinstance(item, dict) and (bool(blocking_attention(item.get("attention") or ())) or any(
        isinstance(item.get(phase), dict) and item[phase].get("state") in {"failed", "unknown"}
        for phase in PHASES))


def failure_summary(values: list[dict[str, Any]], fallback: str, *, advisory: bool = True) -> str:
    """Keep the actionable item failure visible on the collapsed HUD row.

    Real problems come first; advisory notes are named only when `advisory` is
    set, so they never stand in for an error that is not an item.
    """
    for notes in (False, True) if advisory else (False,):
        for item in values:
            if not isinstance(item, dict):
                continue
            details = item.get("attention", [])
            if not isinstance(details, list):
                details = []
            details = [detail for detail in details if isinstance(detail, str) and detail.strip()
                       and detail.startswith(ADVISORY_PREFIX) == notes]
            for name in PHASES:
                phase = item.get(name, {})
                if (not notes and isinstance(phase, dict) and phase.get("state") in {"failed", "unknown"}
                        and isinstance(phase.get("detail"), str) and phase["detail"].strip()):
                    details.append(phase["detail"])
            if details:
                label = ("Chrome recipe" if item.get("item_id") == RECIPE_AGE_ITEM
                         else str(item.get("item_id") or item.get("provider") or "Application"))
                return f"{label}: {' '.join(details[0].removeprefix(ADVISORY_PREFIX).split())}"[:240]
    return " ".join(str(fallback).split())[:240]


def refresh_stage_evidence(document: dict[str, Any]) -> None:
    """Called only while the status lock is held."""
    provider_failed = False
    provider_degraded = False
    for stage in document.get("stages", []):
        if not isinstance(stage, dict) or stage.get("id") not in PROVIDER_STAGES:
            continue
        values = stage.get("provider_results")
        if not isinstance(values, list) or not values:
            continue
        derived = stage_state(values, stage.get("provider_error"))
        state = derived.shown
        message = {"ready": "All provider phases verified", "skipped": "No saved provider items",
                   "degraded": "Provider restoration needs attention; saved intent is preserved",
                   "failed": "Provider restoration needs attention; saved intent is preserved"}[state]
        # The age of a retained recipe is a note about the whole stage, not an item.
        counted = [item for item in values if not (isinstance(item, dict) and item.get("item_id") == RECIPE_AGE_ITEM)]
        current = sum(evidence_state([item]) == "ready" for item in counted)
        if state == "failed":
            # A window that only has a note about its placement is not verified here.
            current = sum(evidence_state([item]) == "ready" and not has_advisory(item) for item in counted)
        if state in {"failed", "degraded"}:
            summary = failure_summary(values, stage.get("provider_error") or message,
                                      advisory=state == "degraded")
            needing = sum(item_needs_attention(item) or has_advisory(item) for item in counted)
            real = bool(stage.get("provider_error")) or any(item_needs_attention(item) for item in values)
            message = (f"{current}/{len(counted)} verified · " + summary if state == "failed" else
                       (f"{needing} of {len(counted)} item(s) need attention · " if needing else "") + summary)
            if stage.get("id") == "browsers" and real:
                # Periodic checkpoints keep the Chrome recipe until the user accepts the live windows.
                message += " · run 'wsctl save' once Chrome looks right"
        stage.update(state=state, message=message, current=current, total=len(counted))
        if state == "failed":
            stage["error"] = str(stage.get("provider_error") or message)
        else:
            stage.pop("error", None)
        login_status._record_stage_event(stage, state, message)
        provider_failed |= state == "failed"
        provider_degraded |= state == "degraded"
    stages = {stage.get("id"): stage for stage in document.get("stages", []) if isinstance(stage, dict)}
    workspace = stages.get("workspace")
    if workspace is not None and workspace.get("provider_completion_pending"):
        # Only promote an aggregate that the startup worker explicitly handed
        # over after all its synchronous category work completed.
        category_states = [stages.get(name, {}).get("state") for name in CATEGORY_STAGES]
        if provider_failed or "failed" in category_states:
            workspace.update(state="failed", message="Workspace restoration needs attention; saved intent is preserved")
        elif any(state not in login_status.TERMINAL_STATES for state in category_states):
            workspace.update(state="waiting", message="Waiting for the remaining applications")
        elif provider_degraded or "degraded" in category_states:
            workspace.update(state="degraded", message="Application restoration completed with unverified details")
            workspace.pop("provider_completion_pending", None)
        else:
            workspace.update(state="ready", message="Application workspace restoration verified", current=1, total=1)
            workspace.pop("error", None)
            workspace.pop("provider_completion_pending", None)
    states = [stage.get("state") for stage in stages.values()]
    if provider_failed or provider_degraded:
        document["overall_message"] = "Application restoration needs attention; saved intent is preserved"
    elif states and all(state in {"ready", "skipped"} for state in states):
        document["overall_message"] = "All login systems are ready"

    if (document.get("mode") == "startup" and states
            and all(state in login_status.TERMINAL_STATES for state in states)):
        target = "failed" if "failed" in states else "completed"
        if document.get("operation_state", "running") in {"running", target}:
            operations.transition(document, target)
