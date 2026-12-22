"""Read-only proof for a retained recipe's newer, intact native browser session.

This selects a reuse-only startup input; it never saves/adopts a checkpoint.
The old recipe remains canonical until a separate successful capture.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from urllib.parse import unquote_to_bytes, urlsplit
from uuid import UUID

from .provider_results import ADVISORY_PREFIX


class ReconciliationRequired(RuntimeError):
    pass


ACTION = ("Browser reconciliation needs review: {reason}. Current windows, tabs and groups were "
          "preserved; no replacement was created. Compare the saved recipe with the current Chrome "
          "windows, then save the current desktop if it is the wanted baseline.")


def reject(reason):
    error = ReconciliationRequired(ACTION.format(reason=reason))
    error.reason = reason
    raise error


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


def navigation_signature(window):
    """Placement equivalence only: keep every HTTP(S) URL byte before '#'."""
    value = deepcopy(window)
    for tab in value.get("tabs", []):
        url = tab.get("url")
        if isinstance(url, str):
            parsed = urlsplit(url)
            if parsed.scheme in {"http", "https"} and parsed.netloc:
                tab["url"] = url.partition("#")[0]
    return window_signature(value)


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
    for byte, and no parameter is new or has another value. The extension's
    sameRestoredUrl applies the same rule.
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


def _same_origin_root_redirect(saved: str, found: str) -> bool:
    try:
        before, after = urlsplit(saved), urlsplit(found)
        def origin(url):
            return url.scheme, url.hostname, url.port if url.port is not None else (443 if url.scheme == "https" else 80)
        return (before.scheme in {"http", "https"} and before.hostname is not None
                and origin(before) == origin(after) and before.path not in {"", "/"}
                and after.path == "/" and not after.query and not after.fragment
                and all(url.username is None and url.password is None for url in (before, after)))
    except ValueError:
        return False


def claimed_redirects(window: dict, values: list) -> tuple:
    """Validate a companion's exact scoped navigation evidence, never a pairing rule."""
    if not isinstance(values, list):
        raise ValueError("Invalid Chrome redirect evidence")
    if not values:
        return ()
    tabs = window["tabs"]
    result = []
    for row in values:
        if (not isinstance(row, dict) or set(row) != {"index", "saved", "found"}
                or type(row["index"]) is not int or not 0 <= row["index"] < len(tabs)
                or row["saved"] != tabs[row["index"]]["url"] or not isinstance(row["found"], str)
                or not _same_origin_root_redirect(row["saved"], row["found"])
                or any(row["index"] == item[0] for item in result)):
            raise ValueError("Invalid Chrome redirect evidence")
        result.append((row["index"], row["saved"], row["found"]))
    return tuple(result)


def same_claimed_redirected_window(saved: dict, found: dict, redirects: tuple) -> bool:
    """Compare an already identity-bound window using only its proven redirects."""
    value = deepcopy(found)
    if len(value["tabs"]) != len(saved["tabs"]):
        return False
    for index, expected, actual in redirects:
        if saved["tabs"][index]["url"] != expected or value["tabs"][index]["url"] != actual:
            return False
        value["tabs"][index]["url"] = expected
    return (same_restored_window(saved, value)
            and [i for i, tab in enumerate(saved["tabs"]) if tab.get("active")]
            == [i for i, tab in enumerate(value["tabs"]) if tab.get("active")])


# Pages Chrome does not reopen on its own; pairing ignores them when ungrouped and unpinned.
_UNRESTORED_PAGES = frozenset({"chrome://newtab", "chrome://new-tab-page", "chrome://whats-new"})


def _pairing_view(window):
    """Window as pairing sees it: without loose, unpinned pages Chrome never restores.

    Only for pairing; the original window is what callers keep. A window that
    would be left without tabs stays as it is.
    """
    tabs = window.get("tabs") if isinstance(window, dict) else None
    if not isinstance(tabs, list):
        return window

    def ignored(tab):
        return (isinstance(tab, dict) and isinstance(tab.get("url"), str)
                and tab.get("group") is None and not tab.get("pinned")
                and tab["url"].rstrip("/").lower() in _UNRESTORED_PAGES)

    kept = [tab for tab in tabs if not ignored(tab)]
    if not kept or len(kept) == len(tabs):
        return window
    return {**window, "tabs": kept}


def _pair_navigation(window):
    return navigation_signature(_pairing_view(window))


def _pair_exact(window):
    return window_signature(_pairing_view(window))


def _placement_signature(window):
    placement = {key: window.get(key) for key in (
        "workspace", "workspace_index", "monitor", "geometry", "geometry_relative", "state")}
    placement["monitor_intent"] = window.get("monitor_intent") or None
    return digest(placement)


def _runtime_identity(window):
    identity = window.get("runtime_identity")
    if (type(window.get("runtime_window_id")) is not int or not isinstance(identity, dict)
            or not isinstance(identity.get("tabs"), list) or not isinstance(identity.get("groups"), list)
            or len(identity["tabs"]) != len(window["tabs"])
            or len(identity["groups"]) != len(window["groups"])
            or any(not isinstance(tab, list) or len(tab) != 2
                   or any(type(item) is not int for item in tab) for tab in identity["tabs"])
            or any(type(group) is not int or group < 0 for group in identity["groups"])
            or len({tab[0] for tab in identity["tabs"]}) != len(identity["tabs"])
            or len(set(identity["groups"])) != len(identity["groups"])):
        reject("current tab/group identities are incomplete")
    return identity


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


def _window_kind(window):
    return window.get("type"), bool(window.get("incognito"))


def _by_runtime_id(window):
    value = window.get("runtime_window_id")
    return value if type(value) is int else -1


def _overlap_pairs(expected, native, *, allow_elimination=True):
    """Pair saved and native windows whose shared tab URLs single each other out.

    Chrome owns tabs and groups and may restore newer content than the saved
    recipe. Windows with identical navigation and one saved destination pair
    first. A remaining pair needs the strictly largest URL overlap from both
    sides, recomputed after each pairing, and the same window type. Placement
    is reversible, so the last window left on each side pairs by elimination.
    Return `(pairs, unpaired_saved, unpaired_native)`: windows that stay
    ambiguous or unmatched are left over rather than guessed. Pairing ignores
    loose pages Chrome does not restore (`_pairing_view`). A navigation group whose
    windows are all exactly equal on both sides is interchangeable, as in
    `_bucket_pairs`: equal counts pair in stable order even for different
    destinations; a mixed group is left to the overlap rules. When nothing pairs, or
    windows that are not exactly equal on both sides (say, native
    windows that differ only by a fragment) would share two destinations,
    every window is left over.
    """
    old = sorted(expected, key=lambda window: str(window.get("id")))
    live = sorted(native, key=_by_runtime_id)
    pairs = []
    complete = len(old) == len(live)
    old_buckets, live_buckets = defaultdict(list), defaultdict(list)
    for window in old:
        old_buckets[_pair_navigation(window)].append(window)
    for window in live:
        live_buckets[_pair_navigation(window)].append(window)
    exact_pairs = set()
    for signature, originals in old_buckets.items():
        current = live_buckets.get(signature, [])
        if len(current) != len(originals):
            continue
        if len({_placement_signature(window) for window in originals}) == 1:
            pairs += zip(originals, current)
            continue
        # Only a bucket whose windows all share one exact signature on both
        # sides is interchangeable; a mixed bucket goes on to the overlap rules.
        if len({_pair_exact(window) for window in originals + current}) == 1:
            matched = list(zip(originals, current))
            pairs += matched
            exact_pairs.update((id(saved), id(live)) for saved, live in matched)
    paired = {id(window) for pair in pairs for window in pair}
    old = [window for window in old if id(window) not in paired]
    live = [window for window in live if id(window) not in paired]
    urls = {id(window): _url_multiset(_pairing_view(window)) for window in old + live}

    def score(saved, current):
        if _window_kind(saved) != _window_kind(current):
            return 0
        return sum((urls[id(saved)] & urls[id(current)]).values())

    navigation = {id(window): _pair_navigation(window) for window in live}
    while old and live:
        for saved in old:
            scores = [(score(saved, current), current) for current in live]
            best = max(value for value, _current in scores)
            winners = [current for value, current in scores if value == best]
            # A tie is harmless only between interchangeable native windows
            # and between saved windows bound for one destination.
            if (best == 0 or (not complete and len(winners) != 1)
                    or len({navigation[id(current)] for current in winners}) != 1):
                continue
            if any(score(other, winners[0]) >= best
                   and (not complete or _placement_signature(other) != _placement_signature(saved))
                   for other in old if other is not saved):
                continue
            pairs.append((saved, winners[0]))
            old = [window for window in old if window is not saved]
            live = [window for window in live if window is not winners[0]]
            break
        else:
            break
    if (allow_elimination and len(old) == 1 and len(live) == 1
            and _window_kind(old[0]) == _window_kind(live[0])):
        pairs.append((old[0], live[0]))
        old, live = [], []
    destinations = defaultdict(set)
    for saved, current in pairs:
        if (id(saved), id(current)) in exact_pairs:
            continue  # Exactly equal windows on both sides are interchangeable.
        destinations[_pair_navigation(current)].add(_placement_signature(saved))
    if not pairs or any(len(places) > 1 for places in destinations.values()):
        return [], sorted(expected, key=lambda window: str(window.get("id"))), sorted(native, key=_by_runtime_id)
    return pairs, old, live


def _bucket_pairs(old_buckets, live_buckets):
    """Pair windows whose navigation matches; only exactly equal windows are interchangeable."""
    pairs, old_left, live_left = [], [], []
    for signature, originals in old_buckets.items():
        lives = sorted(live_buckets[signature], key=_by_runtime_id)
        originals = sorted(originals, key=lambda window: str(window["id"]))
        if len({_placement_signature(window) for window in originals}) == 1:
            pairs += zip(originals, lives)
            continue
        # Different destinations: windows that differ only by a fragment cannot
        # be told apart, but exactly equal windows may be assigned in stable order.
        exact_old, exact_live = defaultdict(list), defaultdict(list)
        for window in originals:
            exact_old[_pair_exact(window)].append(window)
        for window in lives:
            exact_live[_pair_exact(window)].append(window)
        for exact, olds in exact_old.items():
            current = exact_live.pop(exact, [])
            if len(current) == len(olds):
                pairs += zip(olds, current)
            else:
                old_left += olds
                live_left += current
        live_left += [window for rest in exact_live.values() for window in rest]
    return pairs, old_left, live_left


def _pair_profile(expected, native, allow_elimination):
    """Return the (saved, native) pairs and the saved windows left unpaired."""
    ids = [window.get("runtime_window_id") for window in native["windows"]]
    labels = [window.get("id") for window in expected["windows"]]
    if (any(type(value) is not int for value in ids) or len(set(ids)) != len(ids)
            or any(not isinstance(label, str) or not label for label in labels)
            or len(set(labels)) != len(labels)):
        reject("current placement identities are ambiguous")
    old_buckets, live_buckets = defaultdict(list), defaultdict(list)
    for window in expected["windows"]:
        old_buckets[_pair_navigation(window)].append(window)
    for window in native["windows"]:
        live_buckets[_pair_navigation(window)].append(window)
    if (set(old_buckets) != set(live_buckets) or any(
            len(old_buckets[key]) != len(live_buckets[key]) for key in old_buckets)):
        pairs, old_left, _live_left = _overlap_pairs(
            expected["windows"], native["windows"], allow_elimination=allow_elimination)
    else:
        pairs, old_left, _live_left = _bucket_pairs(old_buckets, live_buckets)
    for _saved, live in pairs:
        _runtime_identity(live)  # Incomplete evidence of one window fails this profile only.
    return pairs, old_left


def reconcile_navigation(snapshot, native_profiles, *, allow_elimination=True):
    """Bind a native catalog to saved placement, never to old content.

    A profile whose windows differ only in HTTP(S) fragments, or not at all,
    pairs by its navigation buckets. Otherwise each native window pairs with the
    saved window whose tab URLs single it out (see `_overlap_pairs`); this
    attempt then places the current native tabs and groups at the saved
    destination. Saved windows that stay unpaired, including every window of a
    profile where nothing pairs or whose native catalog is unavailable, are
    listed in the receipt's `unpaired_windows`. Extra native windows are left
    untouched. Only a retained observation, which keeps its separate exact
    contract, is not reconciled here.
    """
    saved = browser_state(snapshot)
    if "latest_observation" in saved:
        return None  # Retained-capture evidence keeps its separate exact contract.
    profiles = profiles_by_name(saved)
    result = deepcopy(saved)
    result_profiles = profiles_by_name(result)
    mappings = {}
    unpaired = {}
    reasons = {}
    for name, expected in profiles.items():
        native = native_profiles.get(name)
        if (not isinstance(native, dict) or any(native.get(key) != expected.get(key)
                for key in ("profile", "profile_directory", "app_id"))
                or not isinstance(native.get("windows"), list)):
            matched, left = [], list(expected["windows"])
        else:
            # Evidence that cannot be trusted fails this profile's windows only.
            try:
                matched, left = _pair_profile(expected, native, allow_elimination)
            except ReconciliationRequired as error:
                matched, left = [], list(expected["windows"])
                reasons[name] = getattr(error, "reason", str(error))
        by_label = {window["id"]: window for window in result_profiles[name]["windows"]}
        mappings[name] = {}
        if left:
            gone = {window["id"] for window in left}
            unpaired[name] = sorted(gone)
            result_profiles[name]["windows"] = [
                window for window in result_profiles[name]["windows"] if window["id"] not in gone]
        for old, live in matched:
            target = by_label[old["id"]]
            if navigation_signature(old) != navigation_signature(live):
                # Only this attempt's catalog carries the current native content;
                # the canonical recipe stays unchanged.
                target["tabs"] = deepcopy(live["tabs"])
                target["groups"] = deepcopy(live["groups"])
            target["_reconcile_window_id"] = live["runtime_window_id"]
            target["_preserve_current_content"] = True
            target["_runtime_identity"] = deepcopy(_runtime_identity(live))
            mappings[name][old["id"]] = live["runtime_window_id"]
    # A profile without a paired window has nothing to bind; its saved windows
    # are reported as unpaired.
    result["profiles"] = [profile for profile in result["profiles"] if profile["windows"]]
    return result, {"schema_version": 1, "state": "matched-reuse-only",
                    "content_basis": "current-native-session",
                    "source_checkpoint_digest": digest(snapshot),
                    "source_browser_digest": recipe_digest(saved),
                    "native_windows": mappings, "unpaired_windows": unpaired,
                    "unpaired_reasons": reasons, "canonical_checkpoint_changed": False}


def can_recreate_ungrouped(saved, pairs_by_profile, native_profiles):
    """Check that every live window of a saved profile is paired and none shares this slot's URLs."""
    saved_urls = _url_multiset(saved)
    if not saved_urls:
        return False
    for name, native in native_profiles.items():
        windows = native["windows"]
        ids = [window["runtime_window_id"] for window in windows]
        if name in pairs_by_profile:  # A profile outside the recipe only has to be URL-disjoint.
            paired_ids = pairs_by_profile[name].values()
            if len(ids) != len(paired_ids) or set(ids) != set(paired_ids):
                return False
        if any(saved_urls & _url_multiset(window) for window in windows):
            return False
    return True


def same_native_inventory(previous, current):
    """Verify the capture's profile, window IDs, tab identities and exact content."""
    if (not isinstance(current, dict) or not isinstance(current.get("windows"), list)
            or any(previous.get(key) != current.get(key)
                   for key in ("profile", "profile_directory", "app_id"))):
        return False

    def inventory(profile):
        return sorted((
            window["runtime_window_id"], window_signature(window), digest(_runtime_identity(window)),
        ) for window in profile["windows"])

    try:
        return inventory(previous) == inventory(current)
    except (KeyError, TypeError, ValueError):
        return False


def _window_binding_problem(saved, live_windows):
    """Return why a paired native window no longer binds, or None.

    Chrome window IDs are unique within a browser session, so after pairing only
    the ID, type and incognito flag matter; tab content may change freely.
    """
    window = next((item for item in live_windows
                   if isinstance(item, dict) and item.get("runtime_window_id") == saved.get("_reconcile_window_id")), None)
    if window is None:
        return "current native window is missing"
    if _window_kind(window) != _window_kind(saved):
        return "current native window type changed"
    return None


def preservation_window_problem(catalog, native_profiles, profile_name, window_id):
    """Return a problem for one preserved window, or None. Other windows are ignored."""
    expected = profiles_by_name(catalog).get(profile_name)
    if expected is None:
        return "current native profile is unknown"
    actual = native_profiles.get(profile_name)
    if not isinstance(actual, dict):
        return "current native profile is unavailable"
    if any(actual.get(key) != expected.get(key) for key in ("profile", "profile_directory", "app_id")):
        return "current native profile identity changed"
    saved = next((item for item in expected["windows"] if item.get("_reconcile_window_id") == window_id), None)
    if saved is None:
        return "current native window is not in the preserved catalog"
    live = actual.get("windows")
    return _window_binding_problem(saved, live if isinstance(live, list) else [])


def preservation_problems(catalog, native_profiles):
    """Map (profile, native window id) to a problem for every unbound catalog window."""
    problems = {}
    for name, expected in profiles_by_name(catalog).items():
        for saved in expected["windows"]:
            window_id = saved.get("_reconcile_window_id")
            problem = preservation_window_problem(catalog, native_profiles, name, window_id)
            if problem:
                problems[(name, window_id)] = problem
    return problems


def verify_navigation_reconciliation(catalog, native_profiles, profile_name=None, window_id=None):
    """Revalidate paired native windows without comparing tab content.

    With `profile_name` and `window_id` only that window is checked; otherwise
    every catalog window is, and the first problem is rejected.
    """
    if profile_name is not None:
        problem = preservation_window_problem(catalog, native_profiles, profile_name, window_id)
        if problem:
            reject(problem)
        return
    for problem in preservation_problems(catalog, native_profiles).values():
        reject(problem)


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


def capture_observation(snapshot, recipe, observed):
    """Bind new captures to their own transaction and exact browser payload."""
    context = snapshot.get("capture_context") or {}
    if context.get("schema_version") == 2:
        return {"schema_version": 2, "capture_id": context.get("capture_id"),
                "captured_at": context.get("completed_at"),
                "browser_digest": digest(observed), "retained_recipe_digest": recipe_digest(recipe),
                "browser_state": observed}
    # Readability for callers replaying a legacy capture; the consumer requires
    # original shutdown producer evidence, never timestamp proximity alone.
    return {"schema_version": 1, "captured_at": str(snapshot.get("created_at", "")),
            "browser_state": observed}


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


def retained_observation(snapshot):
    """Return eligible evidence, rejecting stale/unbound observations without mutation."""
    saved = browser_state(snapshot)
    if "latest_observation" not in saved:
        return None
    evidence = _capture_evidence(snapshot, saved)
    return _validated_observation(snapshot, evidence)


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


def reconcile(snapshot, native_profiles):
    """Exact full-catalog bijection; overlap/count/ordinal guesses never authorize reuse."""
    observed = retained_observation(snapshot)
    if observed is None:
        return None
    profiles = profiles_by_name(observed)
    if set(native_profiles) != set(profiles):
        reject("the complete native profile inventory differs")
    mappings = {}
    for name, expected in profiles.items():
        native = native_profiles[name]
        if any(native.get(key) != expected.get(key) for key in ("profile", "profile_directory", "app_id")):
            reject("native profile identity differs")
        live = native.get("windows", [])
        if len(live) != len(expected["windows"]):
            reject("native window counts differ from the newer observation")
        by_signature = {}
        ids = set()
        for window in live:
            signature = window_signature(window)
            identity = window.get("runtime_window_id")
            if type(identity) is not int or identity in ids or signature in by_signature:
                reject("native windows have ambiguous identities")
            ids.add(identity)
            by_signature[signature] = identity
        for window in expected["windows"]:
            signature = window_signature(window)
            if signature not in by_signature:
                reject("native URLs or group structure differ from the newer observation")
            window["_reconcile_window_id"] = by_signature.pop(signature)
        mappings[name] = {w["id"]: w["_reconcile_window_id"] for w in expected["windows"]}
    return observed, {"schema_version": 1, "state": "matched-reuse-only",
                      "source_checkpoint_digest": digest(snapshot),
                      "observation_digest": digest(snapshot.get("browsers", {}).get("google_chrome", {}).get("latest_observation")),
                      "native_windows": mappings,
                      "canonical_checkpoint_changed": False}
