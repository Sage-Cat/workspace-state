"""What tells Chrome windows apart, and the evidence a kept capture carries."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json
import re
from collections import Counter
from urllib.parse import unquote_to_bytes, urlsplit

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


def browser_state(snapshot):
    return snapshot.get("browsers", {}).get("google_chrome", snapshot.get("chrome", {}))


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
