"""What tells Chrome windows apart, and the evidence a kept capture carries."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json
import math
import re
from collections import Counter
from urllib.parse import unquote_to_bytes, urlsplit
from uuid import UUID

from .provider_results import ADVISORY_PREFIX

# Pages Chrome does not bring back on its own.
_BLANK_PAGES = frozenset({"chrome://newtab", "chrome://new-tab-page", "chrome://whats-new"})


class ReconciliationRequired(RuntimeError):
    pass


def reject(reason):
    raise ReconciliationRequired(reason)


def _plain(value):
    # A filtered login snapshot carries sets of profile names.
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, default=_plain).encode()).hexdigest()


def window_signature(window, *, ignore_group_collapse=False):
    """Ignore runtime/ordinal IDs, titles and focus, never content or group membership."""
    if (not isinstance(window, dict) or window.get("type") not in {"normal", "popup"}
            or type(window.get("incognito")) is not bool):
        reject("invalid window evidence")
    tabs, groups = window.get("tabs"), window.get("groups")
    if not isinstance(tabs, list) or not tabs or not isinstance(groups, list):
        reject("incomplete tab/group evidence")
    descriptors = {}
    for group in groups:
        if (not isinstance(group, dict) or not isinstance(group.get("id"), str)
                or group["id"] in descriptors
                or not isinstance(group.get("title"), str)
                or not isinstance(group.get("color"), str) or not group["color"]
                or type(group.get("collapsed")) is not bool):
            reject("ambiguous group identity")
        members = [i for i, tab in enumerate(tabs) if isinstance(tab, dict)
                   and tab.get("group") == group["id"]]
        if not members or any(tabs[i].get("pinned") for i in members):
            reject("invalid group membership")
        descriptors[group["id"]] = [members, group.get("title", ""),
                                     group.get("color"),
                                     False if ignore_group_collapse else bool(group.get("collapsed"))]
    content = []
    for tab in tabs:
        if (not isinstance(tab, dict) or not isinstance(tab.get("url"), str) or not tab["url"]
                or type(tab.get("pinned")) is not bool):
            reject("missing tab URL")
        group = tab.get("group")
        if group is not None and group not in descriptors:
            reject("missing group evidence")
        content.append([tab["url"], bool(tab.get("pinned")), descriptors.get(group)])
    return json.dumps([window["type"], bool(window.get("incognito")), content],
                      separators=(",", ":"), ensure_ascii=False)


def _form_decode(text):
    if re.search(r"%(?![0-9A-Fa-f]{2})", text):
        return None
    try:
        return unquote_to_bytes(text.replace("+", " ")).decode("utf-8")
    except UnicodeDecodeError:
        return None


def _restored_address(url):
    """The address without its query and the decoded query parameters, or None."""
    if not isinstance(url, str) or not re.match(r"(?i)https?://[^/?#]", url):
        return None
    base, _, query = url.split("#", 1)[0].partition("?")
    pairs = []
    for piece in query.split("&"):
        if not piece:
            continue
        name, _, value = piece.partition("=")
        decoded = (_form_decode(name), _form_decode(value))
        if None in decoded:
            return None
        pairs.append(decoded)
    return base, Counter(pairs)


def same_restored_url(saved, found):
    """A restored tab still shows its saved page: the same address, or one only the page rewrote.

    After Chrome opens a saved HTTP(S) address, the server can re-encode the
    query (`%20` as `+`) and a script can rewrite the fragment, reorder the
    parameters or drop those it has used. The scheme, host and path stay byte
    for byte, and no parameter is new or has another value.
    """
    if saved == found:
        return True
    before, after = _restored_address(saved), _restored_address(found)
    return before is not None and after is not None and before[0] == after[0] and after[1] <= before[1]


def same_restored_window(saved, found):
    """A window shows the saved tabs and groups, apart from addresses its pages rewrote."""
    value = deepcopy(found)
    for tab, original in zip(value["tabs"], saved["tabs"]):
        if same_restored_url(original["url"], tab["url"]):
            tab["url"] = original["url"]
    return window_signature(value) == window_signature(saved)


def profiles_by_name(state):
    if not isinstance(state, dict) or state.get("available") is not True or state.get("errors"):
        reject("browser capture was incomplete")
    profiles = state.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        reject("missing profile evidence")
    result = {}
    for profile in profiles:
        name = profile.get("profile") if isinstance(profile, dict) else None
        if not isinstance(name, str) or not name or name in result:
            reject("ambiguous profile identity")
        if not isinstance(profile.get("windows"), list) or not profile["windows"]:
            reject("empty profile evidence")
        result[name] = profile
    return result


WITNESS_KEY = "retained_browser_capture"
RETAINED_REASON = "retained the saved browsers recipe because restoration did not complete this login"


def browser_state(snapshot):
    return snapshot.get("browsers", {}).get("google_chrome", snapshot.get("chrome", {}))


def recipe_digest(saved):
    recipe = deepcopy(saved)
    recipe.pop("latest_observation", None)
    return digest(recipe)


def _capture_evidence(snapshot, saved):
    if WITNESS_KEY not in snapshot:
        from .checkpoint import category_digest
        records = snapshot.get("category_provenance")
        records = records if isinstance(records, dict) else {}
        evidence = {"created_at": snapshot.get("created_at"),
                "capture_context": snapshot.get("capture_context"),
                "preserved_categories": snapshot.get("capture_errors", {}).get("preserved_categories", []),
                "category_provenance": {key: deepcopy(records.get(key)) for key in ("terminals", "browsers")},
                "terminal_content_digest": category_digest(snapshot, "terminals")}
        if snapshot.get("capture_context") is None and "latest_observation" in saved:
            return recover_legacy_evidence(snapshot)
        return evidence
    witness = snapshot[WITNESS_KEY]
    if (not isinstance(witness, dict) or type(witness.get("schema_version")) is not int
            or witness["schema_version"] != 1 or witness.get("source") != "terminal-autosave"
            or witness.get("browser_digest") != digest(saved)
            or not isinstance(witness.get("capture_evidence"), dict)):
        reject("the preserved browser capture witness is invalid or obsolete")
    return witness["capture_evidence"]


def _content(urls):
    return [url for url in urls if url.rstrip("/").lower() not in _BLANK_PAGES] or urls


def _shared(saved, found):
    """How many saved tabs the open ones show."""
    rest = list(found)
    count = 0
    for url in saved:
        for index, other in enumerate(rest):
            if same_restored_url(url, other):
                del rest[index]
                count += 1
                break
    return count


def pair_windows(saved, open_windows):
    """Which open Chrome window each saved one is, as {saved key: window id}.

    `open_windows` is the companion's window list. A window is the saved one when
    more than half of the tabs of both agree; the closest pairs go first, and
    windows that look the same are taken in order.
    """
    candidates = []
    for order, (key, window) in enumerate(saved.items()):
        kind = (window.get("type") or "normal", bool(window.get("incognito")))
        old = _content([str(tab.get("url") or "") for tab in window.get("tabs") or []])
        for other in open_windows:
            if (other.get("type") or "normal", bool(other.get("incognito"))) != kind:
                continue
            new = _content(other.get("tabs") or [])
            count = _shared(old, new)
            if 2 * count > (total := max(len(old), len(new))):
                candidates.append((-count / total, -count, order, other["id"], key))
    result = {}
    for *_, window_id, key in sorted(candidates, key=lambda item: item[:4]):
        if key not in result and window_id not in result.values():
            result[key] = window_id
    return result


def _url_multiset(window):
    """Tab URLs without HTTP(S) fragments; other schemes stay exact."""
    urls = Counter()
    for tab in window.get("tabs", []):
        url = tab.get("url") if isinstance(tab, dict) else None
        if isinstance(url, str) and url:
            parsed = urlsplit(url)
            web = parsed.scheme in {"http", "https"} and parsed.netloc
            urls[url.partition("#")[0] if web else url] += 1
    return urls


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("missing capture time")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("unscoped capture time")
    return stamp


# Periodic checkpoints run every five minutes. A Chrome recipe that was retained
# while capture failed for six cycles has survived more than a transient browser
# or compositor hiccup, so restoration and `wsctl show` stop presenting it as
# current.
STALE_RECIPE_SECONDS = 30 * 60


def stale_recipe_message(snapshot):
    """Describe a Chrome recipe that capture could not refresh for too long.

    The lag is measured at the moment the snapshot was published, not at the
    moment it is read: the last good capture before a logout stays current for
    the whole night, and only a failure that lasted while the desktop was in
    use counts.
    """
    records = snapshot.get("category_provenance")
    record = records.get("browsers") if isinstance(records, dict) else None
    if not isinstance(record, dict) or record.get("state") != "retained":
        return None
    try:
        lag = (_timestamp(snapshot.get("created_at")) - _timestamp(record.get("captured_at"))).total_seconds()
    except ValueError:
        return None
    if lag < STALE_RECIPE_SECONDS:
        return None
    reason = record.get("retained_reason") or "capture was incomplete"
    return (f"{ADVISORY_PREFIX}lagged {int(lag // 3600)} h {int(lag % 3600 // 60)} min "
            f"behind the desktop when it was saved: the last capture failed ({reason})")


def _observed_placement(window):
    return (window.get("workspace_index"), json.dumps(window.get("monitor", {}).get("index")),
            json.dumps(window.get("geometry"), sort_keys=True))


def carry_ambiguous_placements(current, previous):
    """Give a window that could not be told apart its last known placement.

    A placement is carried only when all of these hold: the window's tab URLs
    name exactly one window in this capture and one in the previous recipe of the
    same profile; the previous window's placement (observed or itself carried)
    is the placement of one of the native windows this window could
    be; and every carry of the profile together gives each window its own native
    window. Otherwise nothing is carried for that profile, and its ambiguous
    windows stay unplaced. The transient `_placement_options` is always removed.
    """
    carried = 0
    old_profiles = {profile.get("profile"): profile for profile in (previous or {}).get("profiles", [])}
    for profile in (current or {}).get("profiles", []):
        windows = profile.get("windows", [])
        old_windows = (old_profiles.get(profile.get("profile")) or {}).get("windows", [])

        def key(window):
            return tuple(sorted(_url_multiset(window).items()))
        keys, old_keys = Counter(key(w) for w in windows), Counter(key(w) for w in old_windows)
        wanted = {}
        for index, window in enumerate(windows):
            options = window.pop("_placement_options", None)
            if window.get("placement_ambiguous") is not True or not options:
                continue
            if keys[key(window)] != 1 or old_keys[key(window)] != 1:
                continue
            old = next(w for w in old_windows if key(w) == key(window))
            if type(old.get("workspace_index")) is not int or not isinstance(old.get("monitor"), dict):
                continue
            natives = [option for option in options
                       if _observed_placement(option["fields"]) == _observed_placement(old)]
            if natives:
                wanted[index] = (old, natives)
        # Every ambiguous window carried or none: a partial carry could not be told from a swap.
        ambiguous = [i for i, w in enumerate(windows) if w.get("placement_ambiguous") is True]
        if len(wanted) != len(ambiguous):
            continue
        owner = {}

        def assign(index, seen):
            for option in wanted[index][1]:
                native = option["native_id"]
                if native not in seen:
                    seen.add(native)
                    if native not in owner or assign(owner[native], seen):
                        owner[native] = index
                        return True
            return False
        if not all(assign(index, set()) for index in wanted):
            continue
        for index, (old, _natives) in wanted.items():
            for field in ("workspace_index", "workspace", "monitor", "monitor_intent", "geometry"):
                if field in old:
                    windows[index][field] = deepcopy(old[field])
            carried += 1
    return carried


def _legacy_binding(saved, observation, evidence, context, captured, outer):
    """Recognize the old shutdown producer contract without inventing a digest.

    V1 did not independently digest the observation. Its original publication
    evidence can establish compatibility, but only the later exact native
    catalog bijection proves live browser content; it grants no adoption.
    """
    records = evidence.get("category_provenance")
    if not isinstance(records, dict):
        raise ValueError("missing legacy publication evidence")
    browser, terminal = records.get("browsers"), records.get("terminals")
    if not isinstance(browser, dict) or not isinstance(terminal, dict):
        raise ValueError("missing legacy category evidence")
    retention = browser.get("retention_evidence")
    terminal_context = terminal.get("capture_context")
    if (observation.get("captured_at") != evidence.get("created_at")
            or outer.microsecond != 0 or captured.replace(microsecond=0) > outer
            or type(browser.get("schema_version")) is not int or browser["schema_version"] != 1
            or browser.get("state") != "retained" or browser.get("retained_reason") != RETAINED_REASON
            or browser.get("content_digest") != recipe_digest(saved)
            or not isinstance(retention, dict) or retention.get("attempted_at") != evidence.get("created_at")
            or retention.get("capture_errors") != []
            or type(terminal.get("schema_version")) is not int or terminal["schema_version"] != 1
            or terminal.get("source") != "shutdown-save"
            or terminal.get("content_digest") != evidence.get("terminal_content_digest")
            or terminal.get("captured_at") != context.get("captured_at")
            or not isinstance(terminal_context, dict)
            or not isinstance(context.get("topology_signature"), str) or not context["topology_signature"]
            or terminal_context.get("topology_signature") != context["topology_signature"]
            or terminal_context.get("captured_at") != context.get("captured_at")
            or context["provider_evidence"].get("terminals", {}).get("state") != "captured"
            or terminal_context.get("provider_evidence") != context["provider_evidence"].get("terminals")):
        raise ValueError("unbound legacy publication")
    if terminal.get("state") == "failed":
        warnings = terminal.get("capture_errors")
        if (not isinstance(warnings, list) or not warnings
                or any(not isinstance(item, str) or not item.endswith("Codex session ID(s) are unresolved")
                       for item in warnings)):
            raise ValueError("partial legacy terminal capture")
    elif terminal.get("state") != "captured" or terminal.get("capture_errors"):
        raise ValueError("partial legacy terminal capture")


def _transaction_binding(saved, observation, evidence, context, captured, outer):
    identity = context.get("capture_id")
    if (not isinstance(identity, str) or str(UUID(identity)) != identity
            or UUID(identity).version != 4):
        raise ValueError("invalid capture identity")
    completed = _timestamp(context.get("completed_at"))
    observed_digest = digest(observation.get("browser_state"))
    if (observation.get("capture_id") != identity
            or observation.get("captured_at") != context.get("completed_at")
            or context.get("snapshot_created_at") != evidence.get("created_at")
            or not captured <= completed or not captured.replace(microsecond=0) <= outer <= completed
            or observation.get("browser_digest") != observed_digest
            or context["provider_evidence"]["browsers"].get("content_digest") != observed_digest
            or observation.get("retained_recipe_digest") != recipe_digest(saved)):
        raise ValueError("unbound transaction content")


def recover_legacy_evidence(snapshot, *, history_directory=None):
    """Recover one exact original publication lost by an old terminal-only hook.

    This is a lookup, not adoption or repair. No time-nearest, content-overlap
    or runtime-ID matching is used, and failed/ambiguous history never gains
    capture authority.
    """
    from .checkpoint import category_digest, history_generations
    saved = browser_state(snapshot)
    observation = saved.get("latest_observation")
    records = snapshot.get("category_provenance")
    terminal = records.get("terminals") if isinstance(records, dict) else None
    browser = records.get("browsers") if isinstance(records, dict) else None
    if (snapshot.get("capture_context") is not None or WITNESS_KEY in snapshot
            or not isinstance(observation, dict) or type(observation.get("schema_version")) is not int
            or observation["schema_version"] != 1 or not isinstance(terminal, dict)
            or type(terminal.get("schema_version")) is not int or terminal["schema_version"] != 1
            or terminal.get("source") != "terminal-autosave" or terminal.get("capture_context") is not None
            or terminal.get("content_digest") != category_digest(snapshot, "terminals")
            or terminal.get("captured_at") != snapshot.get("created_at")
            or terminal.get("state") not in {"captured", "failed"} or not isinstance(browser, dict)
            or RETAINED_REASON not in snapshot.get("capture_errors", {}).get("preserved_categories", [])):
        reject("the newer observation lacks original terminal-autosave ownership")
    if terminal["state"] == "failed":
        warnings = terminal.get("capture_errors")
        if (not isinstance(warnings, list) or not warnings
                or any(not isinstance(item, str) or not item.endswith("Codex session ID(s) are unresolved")
                       for item in warnings)):
            reject("the terminal-autosave capture was incomplete")
    elif terminal.get("capture_errors"):
        reject("the terminal-autosave capture was incomplete")
    try:
        current_stamp = _timestamp(snapshot.get("created_at"))
        generations = history_generations(history_directory)
        matches = []
        for name, candidate in generations:
            context = candidate.get("capture_context")
            if (WITNESS_KEY in candidate or not isinstance(context, dict)
                    or type(context.get("schema_version")) is not int or context["schema_version"] != 1
                    or digest(browser_state(candidate)) != digest(saved)
                    or digest(candidate.get("category_provenance", {}).get("browsers")) != digest(browser)):
                continue
            evidence = _capture_evidence(candidate, browser_state(candidate))
            _validated_observation(candidate, evidence)  # Original complete shutdown producer contract.
            if current_stamp < _timestamp(candidate.get("created_at")):
                continue
            matches.append((name, evidence))
    except (OSError, TypeError, ValueError, AttributeError, RecursionError, ReconciliationRequired):
        reject("the original browser capture history is unavailable or invalid")
    if len(matches) != 1:
        reject("the original browser capture history does not have one exact matching publication")
    name, evidence = matches[0]
    evidence = deepcopy(evidence)
    evidence["history_generation"] = name
    return evidence


def observation_witness(snapshot):
    """Keep validated original evidence, never assign terminal capture time to it."""
    saved = browser_state(snapshot)
    if "latest_observation" not in saved:
        return None
    evidence = _capture_evidence(snapshot, saved)
    _validated_observation(snapshot, evidence)
    return {"schema_version": 1, "source": "terminal-autosave",
            "browser_digest": digest(saved),
            "capture_evidence": deepcopy(evidence)}


def _validated_observation(snapshot, evidence):
    saved = browser_state(snapshot)
    observation = saved["latest_observation"]
    context = evidence.get("capture_context") or {}
    preserved = evidence.get("preserved_categories", [])
    expected = RETAINED_REASON
    if (not isinstance(context, dict) or type(context.get("schema_version")) is not int
            or context["schema_version"] not in {1, 2} or not isinstance(preserved, list)
            or not isinstance(context.get("provider_evidence"), dict)
            or not isinstance(context["provider_evidence"].get("browsers"), dict)):
        reject("the newer observation lacks complete retained-capture evidence")
    if (not isinstance(observation, dict) or type(observation.get("schema_version")) is not int
            or observation["schema_version"] != context["schema_version"]
            or expected not in preserved
            or context.get("provider_evidence", {}).get("browsers", {}).get("state") != "captured"):
        reject("the newer observation lacks complete retained-capture evidence")
    try:
        _timestamp(observation.get("captured_at"))
        captured, outer = _timestamp(context.get("captured_at")), _timestamp(evidence.get("created_at"))
        binding = _legacy_binding if context["schema_version"] == 1 else _transaction_binding
        binding(saved, observation, evidence, context, captured, outer)
    except (KeyError, TypeError, ValueError, AttributeError):
        reject("the newer observation is not bound to its complete capture")
    observed = observation.get("browser_state")
    old_profiles, new_profiles = profiles_by_name(saved), profiles_by_name(observed)
    if set(old_profiles) != set(new_profiles):
        reject("the observed profile set differs from the retained recipe")
    for name, profile in new_profiles.items():
        if any(profile.get(key) != old_profiles[name].get(key)
               for key in ("profile_directory", "app_id")):
            reject("profile configuration changed")
        labels = set()
        signatures = set()
        for window in profile["windows"]:
            signature = window_signature(window)
            label = window.get("id")
            if not isinstance(label, str) or not label or label in labels or signature in signatures:
                reject("observed windows do not have unique content identities")
            labels.add(label)
            signatures.add(signature)
            if (type(window.get("workspace_index")) is not int
                    or window["workspace_index"] < 0 or not isinstance(window.get("monitor"), dict)
                    or type(window["monitor"].get("index")) is not int
                    or window["monitor"]["index"] < 0
                    or not isinstance(window.get("geometry"), dict)
                    or any(type(window["geometry"].get(key)) not in {int, float}
                           or not math.isfinite(window["geometry"][key]) for key in ("x", "y", "width", "height"))
                    or any(window["geometry"][key] <= 0 for key in ("width", "height"))):
                reject("the newer observation lacks exact native placement")
    return deepcopy(observed)


