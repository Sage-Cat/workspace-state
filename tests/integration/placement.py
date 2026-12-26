"""Compares where a window is with where its save says. Only the automated tests ask this."""
from __future__ import annotations

import math
from typing import Any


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
