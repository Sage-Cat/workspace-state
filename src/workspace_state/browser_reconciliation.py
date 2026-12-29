"""What tells Chrome windows apart, and the evidence a kept capture carries."""
from __future__ import annotations

import re
from collections import Counter
from urllib.parse import unquote_to_bytes


# Pages Chrome does not bring back on its own.
_BLANK_PAGES = frozenset({"chrome://newtab", "chrome://new-tab-page", "chrome://whats-new"})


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
