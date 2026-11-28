"""Saved Chrome windows that a login left unpaired, carried through its checkpoints.

When Chrome's own session restore leaves saved windows unpaired, this login's
periodic checkpoints capture the live windows again and keep those saved
windows in the recipe, each tagged with the login in `CARRIED_KEY`. Windows are
found by the tag, never by their label: captures renumber labels. The next
login drops every window tagged by an earlier login before it reconciles, so
a window that stayed away for a whole login is reported once and then forgotten.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from typing import Any

from .browser_reconciliation import _url_multiset, recipe_digest

CARRIED_KEY = "carried_unpaired"


def tag_for(login: dict[str, str]) -> dict[str, Any]:
    return {"schema_version": 1, **login}


def _profile_name(profile: dict[str, Any]) -> str:
    return str(profile.get("profile") or "Default")


def drop_earlier(snapshot: dict[str, Any], login: dict[str, str] | None) -> dict[str, Any]:
    """The snapshot without windows carried by any login but `login` (all, when it is unknown)."""
    from .snapshot_view import _browser_state
    chrome = _browser_state(snapshot)
    tag = tag_for(login) if login is not None else None
    if not any(CARRIED_KEY in window and window[CARRIED_KEY] != tag
               for profile in chrome.get("profiles", []) for window in profile.get("windows", [])):
        return snapshot
    from .cli import _set_browser_state
    result = deepcopy(snapshot)
    chrome = _browser_state(result)
    profiles = []
    for profile in chrome["profiles"]:
        windows = [window for window in profile.get("windows", [])
                   if CARRIED_KEY not in window or window[CARRIED_KEY] == tag]
        if windows or not profile.get("windows"):
            profiles.append({**profile, "windows": windows})
    chrome.pop("latest_observation", None)  # Its digest bound the recipe that held the windows.
    _set_browser_state(result, {**chrome, "profiles": profiles})
    return result


def without_carried(chrome: dict[str, Any], labels: dict[str, set[Any]] | None = None) -> dict[str, Any]:
    """The live part of a recipe: no carried window, none named in `labels`, no profile that only held them."""
    labels = labels or {}
    profiles = []
    for profile in chrome.get("profiles", []):
        skip = labels.get(_profile_name(profile), set())
        windows = [window for window in profile.get("windows", [])
                   if CARRIED_KEY not in window and window.get("id") not in skip]
        if windows or not profile.get("windows"):
            profiles.append({**profile, "windows": windows})
    return {**chrome, "profiles": profiles}


def _key(window: dict[str, Any]):
    return tuple(sorted(_url_multiset(window).items()))


def _candidates(prior: dict[str, Any], receipt: dict[str, Any],
                login: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """Per profile, the windows of `prior` this login carries.

    Windows already tagged with this login carry on. The receipt's labels name
    windows of the recipe startup reconciled, so they are read only while
    `prior` is still exactly that recipe (its digest equals the receipt's).
    """
    tag = tag_for(login)
    seeded = (isinstance(receipt.get("source_browser_digest"), str)
              and recipe_digest(prior) == receipt["source_browser_digest"])
    unpaired = receipt.get("unpaired_windows") if seeded else {}
    result = {}
    for profile in prior.get("profiles", []):
        windows = profile.get("windows", [])
        labels = [window.get("id") for window in windows]
        wanted = unpaired.get(_profile_name(profile), []) if isinstance(unpaired, dict) else []
        result[_profile_name(profile)] = [
            window for window in windows
            if window.get(CARRIED_KEY) == tag
            or (CARRIED_KEY not in window and window.get("id") in wanted and labels.count(window.get("id")) == 1)]
    return result


def carry_labels(prior: dict[str, Any], receipt: dict[str, Any], login: dict[str, str]) -> dict[str, set[Any]]:
    """Labels of the windows `carry` would take from `prior`, per profile.

    They are not live, so a capture must neither match them nor miss them: a
    profile that holds only such windows is not a profile Chrome failed to show.
    """
    return {name: {window.get("id") for window in windows}
            for name, windows in _candidates(prior, receipt, login).items() if windows}


def carry(live: dict[str, Any], prior: dict[str, Any], receipt: dict[str, Any],
          login: dict[str, str]) -> int:
    """Add the windows this login left unpaired to `live`, a fresh capture; return how many.

    `prior` is the saved recipe; `_candidates` picks the windows. A carried
    window equal (by tab URLs) to a live window that no other saved
    window accounts for is not carried: it is open again.
    """
    tag = tag_for(login)
    chosen = _candidates(prior, receipt, login)
    live_profiles = {_profile_name(profile): profile for profile in live.get("profiles", [])}
    carried = 0
    for profile in prior.get("profiles", []):
        name = _profile_name(profile)
        windows = profile.get("windows", [])
        candidates = chosen.get(name, [])
        if not candidates:
            continue
        target = live_profiles.get(name)
        live_windows = target.get("windows", []) if target else []
        others = Counter(_key(window) for window in windows
                         if not any(window is item for item in candidates))
        free = Counter(_key(window) for window in live_windows)
        free.subtract(others)
        used = {window.get("id") for window in live_windows}
        kept = []
        for window in candidates:
            key = _key(window)
            if key and free[key] > 0:
                free[key] -= 1
                continue
            copy = deepcopy(window)
            label = str(copy.get("id"))
            while label in used:
                label = "carried-" + label
            used.add(label)
            copy["id"] = label
            copy[CARRIED_KEY] = tag
            kept.append(copy)
        if not kept:
            continue
        if target is None:
            target = {**{key: deepcopy(value) for key, value in profile.items() if key != "windows"},
                      "windows": []}
            live.setdefault("profiles", []).append(target)
        target.setdefault("windows", []).extend(kept)
        carried += len(kept)
    return carried
