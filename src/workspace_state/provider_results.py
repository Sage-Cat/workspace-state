"""Provider evidence and placement semantics, independent of app transports/HUD."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any, Iterable

from .util import CommandError

NATIVE_HANDOFF_PREFIX = 'native-handoff:'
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


def native_handoff_token(result: dict[str, Any]) -> str | None:
    """Tag only a receipt that owns both staging and the final destination."""
    token = result.get('token')
    if result.get('handoff_owned') is True and isinstance(token, str) and token:
        return NATIVE_HANDOFF_PREFIX + token
    return None


class EvidenceState(str, Enum):
    UNKNOWN = 'unknown'
    WAITING = 'waiting'
    VERIFIED = 'verified'
    FAILED = 'failed'
    SKIPPED = 'skipped'


@dataclass(frozen=True)
class PhaseEvidence:
    state: EvidenceState = EvidenceState.UNKNOWN
    detail: str = ''
    retryable: bool = False
    request_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        result = {'state': self.state.value, 'detail': self.detail, 'retryable': self.retryable}
        if self.request_id:
            result['request_id'] = self.request_id
        return result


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
    native_window_id: int | None = None  # Ephemeral, never written to startup receipts.
    chrome_redirects: tuple = ()
    chrome_window_id: int | None = None

    @property
    def success(self) -> bool:
        return not blocking_attention(self.attention) and all(phase.state in {EvidenceState.VERIFIED, EvidenceState.SKIPPED}
                                         for phase in (self.identity, self.content, self.placement))

    @property
    def retryable(self) -> bool:
        return any(phase.retryable for phase in (self.identity, self.content, self.placement))

    def to_dict(self) -> dict[str, Any]:
        return {'provider': self.provider, 'item_id': self.item_id,
                'identity': self.identity.to_dict(), 'content': self.content.to_dict(),
                'placement': self.placement.to_dict(), 'attention': list(self.attention),
                'created': self.created, 'reused': self.reused,
                'success': self.success, 'retryable': self.retryable,
                **({'chrome_redirects': [list(row) for row in self.chrome_redirects],
                    'chrome_window_id': self.chrome_window_id} if self.chrome_redirects else {})}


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


class PlacementPending(CommandError):
    """An accepted compositor request still needs observation on a later retry."""
    def __init__(self, message: str, request_id: str | None = None):
        super().__init__(message)
        self.request_id = request_id


def waiting_only(results) -> bool:
    """Pending work is distinct from failed identity/content or user attention."""
    results = tuple(results)
    return bool(results) and any(phase.state == EvidenceState.WAITING for result in results
                                for phase in (result.identity, result.content, result.placement)) and all(
        not blocking_attention(result.attention) and all(phase.state in {EvidenceState.VERIFIED, EvidenceState.SKIPPED, EvidenceState.WAITING}
                                     for phase in (result.identity, result.content, result.placement))
        for result in results)


def placement_pending(result: dict[str, Any]) -> bool:
    return result.get("status") in {"accepted", "deferred", "applied"} or bool(result.get("deferred"))


def placement_accepted(result: dict[str, Any]) -> bool:
    """Acceptance permits observation/retry, but never proves completion."""
    return result.get('placed') is True or result.get('status') in {'accepted', 'deferred', 'applied', 'verified'}


def _valid_rectangle(rect: Any) -> bool:
    return (isinstance(rect, dict)
            and all(type(rect.get(key)) is int for key in ('x', 'y', 'width', 'height'))
            and rect['width'] > 0 and rect['height'] > 0)


def _clamped_normal_frame(window: dict[str, Any], target: dict[str, Any]) -> dict[str, int] | None:
    """Mirror WinCtl's normal-frame clamp against the observed work area."""
    if target.get('state') != 'normal' or not target.get('clamp', True):
        return None
    geometry = target.get('geometry')
    monitor = window.get('monitor_geometry')
    area = window.get('monitor_work_area')
    if not all(_valid_rectangle(rect) for rect in (geometry, monitor, area)):
        return None
    if (area['x'] < monitor['x'] or area['y'] < monitor['y']
            or area['x'] + area['width'] > monitor['x'] + monitor['width']
            or area['y'] + area['height'] > monitor['y'] + monitor['height']):
        return None
    # WinCtl's client converts global saved coordinates to the saved monitor
    # origin; the compositor then projects them onto the resolved monitor.
    coordinate_space = target.get('coordinate_space')
    origin = target.get('monitor_geometry')
    if coordinate_space == 'global' or (not coordinate_space and origin):
        origin = origin or monitor
        if not isinstance(origin, dict) or any(type(origin.get(key)) is not int for key in ('x', 'y')):
            return None
    elif coordinate_space in (None, '', 'monitor'):
        origin = {'x': 0, 'y': 0}
    else:
        return None
    requested = {**geometry, 'x': geometry['x'] - origin['x'] + monitor['x'],
                 'y': geometry['y'] - origin['y'] + monitor['y']}
    width = min(requested['width'], area['width'])
    height = min(requested['height'], area['height'])
    clamped = {'x': max(area['x'], min(requested['x'], area['x'] + area['width'] - width)),
               'y': max(area['y'], min(requested['y'], area['y'] + area['height'] - height)),
               'width': width, 'height': height}
    # Only the precise constrained rectangle is an alternative to the raw
    # saved frame; an unconstrained mismatch must remain a failure.
    return clamped if any(clamped[key] != requested[key] for key in clamped) else None


def placement_matches(window: dict[str, Any], target: dict[str, Any], *, tolerance: int = 1) -> bool:
    if any(window.get(key) != target.get(key) for key in ('workspace', 'monitor', 'state')):
        return False
    if target.get('state') in {'maximized', 'fullscreen'}:
        return True  # Mutter, not a saved rectangle, owns these dimensions.
    actual = (window.get('geometry_relative') if target.get('coordinate_space') == 'monitor'
              else window.get('geometry')) or {}
    expected = target.get('geometry') or {}
    if not expected:
        return True
    try:
        if all(abs(float(actual[key]) - float(value)) <= tolerance for key, value in expected.items()):
            return True
    except (KeyError, TypeError, ValueError):
        pass
    clamped = _clamped_normal_frame(window, target)
    actual = window.get('geometry')
    return (clamped is not None and _valid_rectangle(actual)
            and all(abs(actual[key] - value) <= tolerance for key, value in clamped.items()))


def placement_frame_matches(window: dict[str, Any], target: dict[str, Any], *, tolerance: int = 3) -> bool:
    """Observe client frame acknowledgement as well as compositor state flags."""
    if not placement_matches(window, target, tolerance=tolerance):
        return False
    if target.get('state') not in {'maximized', 'fullscreen'}:
        return True
    actual = window.get('geometry') or {}
    monitor = window.get('monitor_geometry') or target.get('monitor_geometry') or {}
    expected = window.get('monitor_work_area') if target['state'] == 'maximized' else monitor
    try:
        rectangles = (actual, expected or monitor)
        if any(not isinstance(rect[key], (int, float)) or not math.isfinite(rect[key])
               for rect in rectangles for key in ('x', 'y', 'width', 'height')):
            return False
        if any(rect['width'] <= 0 or rect['height'] <= 0 for rect in rectangles):
            return False
        if expected:
            return all(abs(actual[key] - expected[key]) <= tolerance for key in ('x', 'y', 'width', 'height'))
        # Older companions omit work areas. Containment permits current panel
        # struts while rejecting an old larger-monitor frame. Never compare a
        # maximized window with its obsolete saved normal rectangle.
        return (actual['x'] >= monitor['x'] - tolerance
                and actual['y'] >= monitor['y'] - tolerance
                and actual['x'] + actual['width'] <= monitor['x'] + monitor['width'] + tolerance
                and actual['y'] + actual['height'] <= monitor['y'] + monitor['height'] + tolerance)
    except (KeyError, TypeError, ValueError):
        return False
