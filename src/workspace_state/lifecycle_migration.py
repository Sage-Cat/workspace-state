"""Read-only, fail-closed import planning for legacy workspace checkpoints.

The result contains private recipes and recovery evidence. A caller must persist
it privately, recheck source digests before applying, and never launch recipes
from the unassigned list without resolving their attention.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import checkpoint, pending, storage
from .browser import browser_windows
from .agent_deck_restore import scope_contains, scopes
from .snapshot_view import _browser_state, _terminal_records
from .workspace_switch import _project


CURRENT = "snapshots/current.json"
LAST_GOOD = "recovery/current.last-good.json"
HISTORY = "recovery/history"
HISTORY_LIMIT = 8
HISTORY_MAX_BYTES = 16 * 1024 * 1024
_HISTORY_NAME = re.compile(r"\d{8}T\d{12}Z-([a-f0-9]{20})\.json")
ARCHIVES = "workspaces"
ORDER = "workspace-order.json"
CATEGORY_FIELDS = {
    "terminals": ("sessions", "terminals", "agent_deck"),
    "browsers": ("browsers", "chrome"),
    "vscode": ("vscode",),
    "file-manager": ("file_manager",),
    "social-apps": ("social_apps",),
}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate object key")
        result[key] = value
    return result


def _nonfinite(_value):
    raise ValueError("non-finite number")


class _Sources:
    def __init__(self, root: Path):
        self.root = root
        self.digests: dict[str, str] = {}
        self.warnings: list[str] = []

    def _directory(self, parts):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            for part in parts:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    def names(self, path: str, *, bound: int = 128) -> list[str]:
        try:
            fd = self._directory(Path(path).parts)
        except FileNotFoundError:
            return []
        try:
            names = []
            with os.scandir(fd) as entries:
                for entry in entries:
                    names.append(entry.name)
                    if len(names) > bound:
                        raise ValueError("legacy directory inventory exceeds its bound")
            return sorted(names)
        finally:
            os.close(fd)

    def read(self, path: str) -> dict | list:
        parts = Path(path).parts
        directory = self._directory(parts[:-1])
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         dir_fd=directory)
            try:
                before = os.fstat(fd)
                if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                        or before.st_mode & 0o022 or not 0 < before.st_size <= HISTORY_MAX_BYTES):
                    raise ValueError("unsafe or oversized legacy file")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    raw = stream.read(HISTORY_MAX_BYTES + 1)
                after = os.fstat(fd)
                if (len(raw) != before.st_size or
                        (before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
                        (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                    raise ValueError("legacy file changed while read")
            finally:
                os.close(fd)
        finally:
            os.close(directory)
        self.digests[path] = hashlib.sha256(raw).hexdigest()
        value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_nonfinite)
        if not isinstance(value, (dict, list)):
            raise ValueError("legacy document is not an object or list")
        return value

    def optional(self, path: str):
        try:
            return self.read(path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, UnicodeError, RecursionError):
            self.warnings.append(f"Unreadable or unsafe legacy file: {path}")
            return None

    def history(self) -> list[tuple[str, dict]]:
        try:
            names = [name for name in self.names(HISTORY) if _HISTORY_NAME.fullmatch(name)]
        except (OSError, ValueError):
            self.warnings.append("Cannot inventory legacy history")
            return []
        if len(names) > HISTORY_LIMIT:
            self.warnings.append("Legacy history exceeds its generation bound")
            return []
        result = []
        for name in reversed(names):
            path = f"{HISTORY}/{name}"
            raw = self.optional(path)
            if raw is None:
                continue
            expected = _HISTORY_NAME.fullmatch(name).group(1)
            actual = hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]
            if expected != actual:
                self.warnings.append(f"Legacy history hash mismatch: {path}")
                continue
            try:
                value = checkpoint.migrate(raw)
                storage.validate(value)
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                self.warnings.append(f"Invalid legacy history generation: {path}")
                continue
            result.append((path, value))
        return result


def _workspace_names(snapshot) -> list[str]:
    desktop = snapshot.get("desktop")
    names = desktop.get("workspace_names", []) if isinstance(desktop, dict) else []
    return names if (isinstance(names, list) and all(isinstance(name, str) for name in names)) else []


def _workspace_name(snapshot, placement) -> str | None:
    if not isinstance(placement, dict):
        return None
    names = _workspace_names(snapshot)
    name = placement.get("workspace_name")
    # A nonempty name is the stable identity. The saved index may differ after
    # an old workspace switch; never reinterpret a nonempty unknown name.
    if not name and type(placement.get("workspace")) is int:
        index = placement["workspace"]
        name = names[index] if 0 <= index < len(names) else None
    if not isinstance(name, str) or not name:
        return None
    if sum(candidate.casefold() == name.casefold() for candidate in names) > 1:
        return None
    return name


def _category_records(snapshot, category):
    """Yield candidate records and placements even for a malformed provider."""
    if category == "terminals":
        try:
            rows = _terminal_records(snapshot)
        except (TypeError, KeyError, AttributeError):
            rows = []
        for row in rows:
            if isinstance(row, dict):
                yield row, row.get("placement")
    elif category == "browsers":
        browser = _browser_state(snapshot)
        for profile in browser.get("profiles", []) if isinstance(browser.get("profiles"), list) else []:
            if not isinstance(profile, dict):
                continue
            for window in profile.get("windows", []) if isinstance(profile.get("windows"), list) else []:
                if isinstance(window, dict):
                    yield window, {"workspace_name": window.get("workspace"), "workspace": window.get("workspace_index")}
    elif category == "social-apps":
        apps = snapshot.get("social_apps")
        for app in apps.values() if isinstance(apps, dict) else []:
            if not isinstance(app, dict):
                continue
            for window in app.get("windows", []) if isinstance(app.get("windows"), list) else []:
                if isinstance(window, dict):
                    yield window, window
    else:
        record = snapshot.get(category.replace("-", "_"))
        windows = record.get("windows", []) if isinstance(record, dict) else []
        for row in windows if isinstance(windows, list) else []:
            if isinstance(row, dict):
                yield row, row.get("placement")


def _pending_recipe(snapshot, key):
    category = pending.category_of(key)
    if category in ("vscode", "file-manager"):
        make_key = pending.vscode_key if category == "vscode" else pending.file_manager_key
        matches = [row for row, _ in _category_records(snapshot, category) if make_key(row) == key]
        return matches[0] if len(matches) == 1 else None
    if category == "social-apps":
        return (snapshot.get("social_apps") or {}).get(key.partition(":")[2])
    if category == "terminals":
        prefix, _, ident = key.partition(":")
        if prefix == "agent-deck":
            rows = (snapshot.get("agent_deck") or {}).get("sessions", [])
            matches = [row for row in rows if pending.deck_item(row) == key]
            return matches[0] if len(matches) == 1 else None
        candidates = []
        for session in snapshot.get("sessions", []):
            matches = prefix == "session" and session["name"] == ident
            for window in session.get("windows", []):
                for pane in window.get("panes", []):
                    found = pending.identity(pane)
                    matches |= bool(found and pending.conversation_item(found) == key)
                    matches |= bool("agent_deck" in pane and pending.dashboard_item(session["name"], pane["agent_deck"]) == key)
            if matches:
                candidates.append(session)
        if len(candidates) == 1:
            session = candidates[0]
            return {"session": session, "terminals": [row for row in _terminal_records(snapshot)
                                                     if row["session"] == session["name"]]}
    return None


def _empty(snapshot):
    desktop = snapshot.get("desktop")
    desktop = deepcopy(desktop) if isinstance(desktop, dict) else {}
    desktop["workspace_names"] = _workspace_names(snapshot)
    return {"version": checkpoint.CURRENT_VERSION, "name": "current",
            "desktop": desktop,
            "sessions": [], "terminals": []}


class _Plan:
    def __init__(self, names: Mapping[str, str]):
        self.names = dict(names)
        self.rows = {wid: {"desired": "active", "snapshot": None, "attention": [], "transition": None}
                     for wid in names}
        counts = Counter(name.casefold() for name in names.values() if isinstance(name, str))
        self.by_name = {name: wid for wid, name in names.items()
                        if isinstance(name, str) and name and counts[name.casefold()] == 1}
        self.unassigned: list[dict] = []
        for wid, name in names.items():
            if not isinstance(name, str) or self.by_name.get(name) != wid:
                self.fence({wid}, "Workspace mapping is missing or ambiguous")

    def fence(self, ids, message):
        for wid in ids:
            row = self.rows[wid]
            row["desired"] = "parked"
            if message not in row["attention"]:
                row["attention"].append(message)

    def owner(self, snapshot, placement):
        return self.by_name.get(_workspace_name(snapshot, placement))

    def quarantine(self, source, kind, data, **details):
        self.unassigned.append({"source": source, "kind": kind, "data": deepcopy(data), **details})

    def category_owners(self, snapshot, category):
        return {self.owner(snapshot, placement) for _, placement in _category_records(snapshot, category)}

    def _recover_window_records(self, snapshot, source, category, empty, *, archive_owner):
        """One malformed editor/file-manager window need not discard its peers."""
        if category not in {"vscode", "file-manager"}:
            return None
        field = category.replace("-", "_")
        record = snapshot.get(field)
        windows = record.get("windows") if isinstance(record, dict) else None
        if not isinstance(windows, list):
            return None
        valid, invalid = [], []
        for window in windows:
            try:
                storage.validate({**empty, field: {**record, "windows": [window]}})
            except (ValueError, TypeError, KeyError, AttributeError):
                invalid.append(window)
            else:
                valid.append(window)
        if not valid or not invalid:
            return None
        recovered = {field: {**record, "windows": valid}}
        try:
            storage.validate({**empty, **recovered})
        except (ValueError, TypeError, KeyError, AttributeError):
            return None
        for window in invalid:
            wid = self.owner(snapshot, window.get("placement")) if isinstance(window, dict) else None
            affected = {archive_owner} if archive_owner else {wid} if wid is not None else self.rows
            self.fence(affected, f"Invalid {category} window requires review")
            self.quarantine(source, "invalid_window", window, category=category)
        return recovered

    def recover_categories(self, raw, source, history, *, archive_owner=None):
        """Validate category recipes before projection and carry only bound pending keys."""
        try:
            snapshot = checkpoint.migrate(raw)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            self.quarantine(source, "unsupported_checkpoint", raw)
            self.fence({archive_owner} if archive_owner else self.rows, "Checkpoint schema is invalid or unsupported")
            return None
        if snapshot.get("capture_errors") or snapshot.get("capture_warnings"):
            self.quarantine(source, "incomplete_capture", {key: snapshot[key] for key in ("capture_errors", "capture_warnings") if key in snapshot})
            self.fence({archive_owner} if archive_owner else self.rows, "Incomplete legacy capture requires review")
        empty = _empty(snapshot)
        clean = deepcopy(empty)
        known = set().union(*CATEGORY_FIELDS.values())
        # Category provenance and whole-capture evidence cannot authorize a
        # projected recipe; retain the original source, bound by its digest.
        if "created_at" in snapshot:
            clean["created_at"] = snapshot["created_at"]
        for category, fields in CATEGORY_FIELDS.items():
            values = {key: snapshot[key] for key in fields if key in snapshot}
            if not values:
                continue
            candidate = {**empty, **values}
            try:
                storage.validate(candidate)
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                recovered = self._recover_window_records(snapshot, source, category, empty,
                                                         archive_owner=archive_owner)
                if recovered is not None:
                    clean.update(deepcopy(recovered))
                    continue
                owners = self.category_owners(snapshot, category)
                affected = {archive_owner} if archive_owner else owners if owners and None not in owners else self.rows
                self.fence(affected, f"Invalid {category} recipe requires review")
                self.quarantine(source, "invalid_category", values, category=category)
                continue
            clean.update(deepcopy(values))
        # Old terminal recipes may synthesize attached clients, but the
        # canonical projection operates on explicit terminal records.
        if "terminals" not in snapshot:
            clean["terminals"] = _terminal_records({k: v for k, v in clean.items() if k != "terminals"})
        if "browsers" in clean:
            clean.pop("chrome", None)  # migrated v3 dual representation
        entries = snapshot.get("pending", {})
        if not isinstance(entries, dict):
            self.quarantine(source, "invalid_pending_index", entries)
            self.fence({archive_owner} if archive_owner else self.rows, "Invalid pending index requires review")
            entries = {}
        valid = {}
        for key, entry in entries.items():
            try:
                pending.validate({**clean, "pending": {key: entry}})
            except (ValueError, TypeError, KeyError, AttributeError):
                category = pending.category_of(key)
                details = {"key": key}
                prior_owners = set()
                if category:
                    for old_source, old in history:
                        prior = _pending_recipe(old, key)
                        if prior is None:
                            continue
                        details["prior"] = {"source": old_source, "recipe": prior}
                        if category in ("vscode", "file-manager"):
                            prior_owners.add(self.owner(old, prior.get("placement")))
                            # Newly keyed projects may be the changed identity.
                            # Fence their destination too, without guessing a rekey.
                            make_key = pending.vscode_key if category == "vscode" else pending.file_manager_key
                            old_keys = {make_key(row) for row, _ in _category_records(old, category)}
                            prior_owners.update(self.owner(clean, place) for row, place in _category_records(clean, category)
                                                if make_key(row) not in old_keys)
                        break
                self.quarantine(source, "unresolved_pending", entry, **details)
                owners = prior_owners or (self.category_owners(clean, category) if category else set())
                affected = {archive_owner} if archive_owner else owners if owners and None not in owners else self.rows
                self.fence(affected, "Pending recipe identity changed or is missing; review before restore")
            else:
                valid[key] = deepcopy(entry)
        if valid:
            clean["pending"] = valid
        # The input remains on disk. Record any unrecognized top-level fields
        # separately if they are not ordinary legacy metadata.
        extra = {key: value for key, value in snapshot.items() if key not in known and key not in {
            "version", "name", "created_at", "desktop", "pending", "capture_context", "category_provenance",
            "capture_errors", "capture_warnings", "archived", "browser_observation_witness",
        }}
        if extra:
            self.quarantine(source, "legacy_metadata", extra)
        return clean

    def project(self, snapshot, source):
        destinations = defaultdict(set)
        for row in _terminal_records(snapshot):
            destinations[row["session"]].add(self.owner(snapshot, row.get("placement")))
        shared = {name for name, owners in destinations.items() if len(owners) != 1 or None in owners}
        detached = {session["name"] for session in snapshot.get("sessions", [])} - set(destinations)
        dashboards = [(session["name"], scope) for session in snapshot.get("sessions", [])
                      for scope in scopes([session])]
        for index, (name, recipe) in enumerate(dashboards):
            for other_name, other in dashboards[index + 1:]:
                if (name != other_name and destinations[name] != destinations[other_name]
                        and (scope_contains(recipe, other) or scope_contains(other, recipe))):
                    shared.update((name, other_name))
        shared_records = []
        chrome_windows = list(browser_windows(_browser_state(snapshot)))
        chrome_keys = Counter((profile["profile"], window.get("id")) for profile, window in chrome_windows
                              if isinstance(window.get("id"), str))
        shared_records.extend(window for profile, window in chrome_windows
                              if not isinstance(window.get("id"), str)
                              or chrome_keys[(profile["profile"], window["id"])] > 1)
        for app in (snapshot.get("social_apps") or {}).values():
            records = app.get("windows", [])
            owners = {self.owner(snapshot, row) for row in records}
            if len(owners) > 1:
                shared_records.extend(records)
        for category, make_key in (("vscode", pending.vscode_key), ("file-manager", pending.file_manager_key)):
            records = [row for row, _ in _category_records(snapshot, category)]
            counts = Counter(make_key(row) for row in records)
            shared_records.extend(row for row in records if counts[make_key(row)] > 1)

        def owner(item, placement):
            if item.get("session") in shared or ("windows" in item and item.get("name") in detached):
                return None
            if item in shared_records:
                return None
            return self.owner(snapshot, placement)

        projections = {wid: _project(snapshot, lambda item, place, wid=wid: owner(item, place) == wid,
                                     include_detached=False) for wid in self.rows}
        orphan = _project(snapshot, lambda item, place: owner(item, place) is None, include_detached=True)
        # The global agent catalogue can match overlapping parent and child
        # dashboard scopes. Only a uniquely associated row may follow a slot.
        inventory = (snapshot.get("agent_deck") or {}).get("sessions", [])
        picked = {wid: [] for wid in projections}
        unresolved = []
        for row in inventory:
            owners = [wid for wid, value in projections.items()
                      if any(scope_contains(recipe, row) for recipe in scopes(value["sessions"]))]
            if len(owners) == 1 and not any(scope_contains(recipe, row) for recipe in scopes(orphan["sessions"])):
                picked[owners[0]].append(row)
            else:
                unresolved.append(row)
                if owners:
                    self.fence(owners, "Agent catalog scope is shared or ambiguous")
        for wid, value in [(None, orphan), *projections.items()]:
            value["version"] = checkpoint.CURRENT_VERSION
            if "agent_deck" in value:
                value["agent_deck"]["sessions"] = unresolved if wid is None else picked[wid]
            # Preserve only exact pending bindings. _project uses live_keys,
            # which omits some valid unresolved terminal receipts.
            value.pop("pending", None)
        for key, entry in snapshot.get("pending", {}).items():
            matches = []
            for wid, value in [(None, orphan), *projections.items()]:
                try:
                    pending.validate({**value, "pending": {key: entry}})
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
                matches.append((wid, value))
            if len(matches) == 1:
                matches[0][1].setdefault("pending", {})[key] = deepcopy(entry)
            elif matches:
                self.quarantine(source, "ambiguous_pending", entry, key=key)
                self.fence({wid for wid, _ in matches if wid is not None}, "Pending item matches several workspaces")
            else:
                self.quarantine(source, "unassigned_pending", entry, key=key)
        for name in shared:
            self.fence(destinations[name] - {None}, "Tmux session has clients on multiple or unknown workspaces")
        for category in CATEGORY_FIELDS:
            for item, placement in _category_records(snapshot, category):
                wid = self.owner(snapshot, placement)
                if wid is not None and owner(item, placement) is None:
                    self.fence({wid}, f"Shared or ambiguous {category} recipe retained for review")
        # Background-only app records are not workspace-owned.
        for app, record in (snapshot.get("social_apps") or {}).items():
            if not record.get("windows") and record.get("running"):
                for value in projections.values():
                    value["social_apps"][app].update(running=False, mode="stopped")
                orphan.setdefault("social_apps", {})[app] = deepcopy(record)
        if (orphan.get("sessions") or orphan.get("terminals") or unresolved or orphan.get("pending")
                or any(list(_category_records(orphan, category)) for category in CATEGORY_FIELDS)
                or any(value.get("running") for value in (orphan.get("social_apps") or {}).values())):
            self.quarantine(source, "unassigned_recipes", orphan)
        for wid, value in projections.items():
            try:
                storage.validate(value)
            except (ValueError, TypeError, KeyError, AttributeError):
                self.quarantine(source, "invalid_projection", value, workspace=wid)
                self.fence({wid}, "Projected recipe failed validation")
                projections[wid] = None
        return projections


    def fence_cross_source_conflicts(self) -> None:
        """An archive and a global recipe can each contain the same owner.

        Keep alternatives together for explicit reconciliation rather than let
        one workspace's automatic restore claim another workspace's recipe.
        """
        owners = defaultdict(set)
        dashboards = []
        for wid, row in self.rows.items():
            value = row["snapshot"]
            if value is None:
                continue
            for session in value["sessions"]:
                owners[("tmux", session["name"])].add(wid)
                dashboards.extend((wid, scope) for scope in scopes([session]))
            for category, key_function in (("vscode", pending.vscode_key),
                                           ("file-manager", pending.file_manager_key)):
                for item, _ in _category_records(value, category):
                    owners[(category, key_function(item))].add(wid)
            for app, record in (value.get("social_apps") or {}).items():
                if record.get("windows"):
                    owners[("social-apps", app)].add(wid)
            for profile, window in browser_windows(_browser_state(value)):
                owners[("browsers", profile["profile"], window.get("id"))].add(wid)
            for item in (value.get("agent_deck") or {}).get("sessions", []):
                owners[("agent-deck", pending.deck_item(item))].add(wid)
        conflicts = set().union(*(ids for ids in owners.values() if len(ids) > 1))
        for index, (wid, scope) in enumerate(dashboards):
            for other_wid, other in dashboards[index + 1:]:
                if wid != other_wid and (scope_contains(scope, other) or scope_contains(other, scope)):
                    conflicts.update((wid, other_wid))
        if conflicts:
            alternatives = {wid: self.rows[wid]["snapshot"] for wid in sorted(conflicts)}
            self.quarantine("legacy imports", "cross_workspace_conflict", alternatives)
            for wid in conflicts:
                self.rows[wid]["snapshot"] = None
            self.fence(conflicts, "Conflicting workspace recipes require choosing one recovery owner")


def _archive_path(name: str) -> str:
    return f"{ARCHIVES}/{hashlib.sha256(name.casefold().encode()).hexdigest()}.json"


def _valid_archive(raw, path):
    return (isinstance(raw, dict) and type(raw.get("version")) is int and raw["version"] == 1
            and isinstance(raw.get("name"), str) and _archive_path(raw["name"]) == path
            and raw.get("phase") in {"off", "on", "closing", "opening"}
            and isinstance(raw.get("snapshot"), dict) and isinstance(raw.get("originals"), dict)
            and isinstance(raw.get("epoch"), str) and isinstance(raw.get("token"), str))


def plan_migration(source_root: Path, workspaces: Mapping[str, str]) -> dict:
    """Plan independent imports without modifying, locking or restoring legacy data.

    Unknown or corrupt state is fenced, not interpreted as permission to restore.
    `unassigned` is recovery material only; it is never an executable queue.
    """
    sources = _Sources(source_root)
    plan = _Plan(workspaces)
    history = sources.history()
    current = sources.optional(CURRENT)
    last_good = sources.optional(LAST_GOOD)
    if isinstance(last_good, dict):
        try:
            value = checkpoint.migrate(last_good)
            storage.validate(value)
        except (ValueError, TypeError, KeyError, AttributeError):
            sources.warnings.append("Legacy last-good snapshot is invalid")
        else:
            history.insert(0, (LAST_GOOD, value))
    source = CURRENT
    clean = plan.recover_categories(current, source, history) if current is not None else None
    if clean is None:
        plan.fence(plan.rows, "Current checkpoint unavailable; approve any fallback restore")
        if history:
            source, clean = history[0]
            clean = plan.recover_categories(clean, source, history)
        elif isinstance(last_good, dict):
            source = LAST_GOOD
            clean = plan.recover_categories(last_good, source, history)
    names = _workspace_names(clean) if clean else []
    if clean is not None:
        for wid, snapshot in plan.project(clean, source).items():
            plan.rows[wid]["snapshot"] = snapshot
    # Off removes the named slot. An absent slot without its archive cannot be
    # inferred active. The old order is evidence only, never a launch recipe.
    order = sources.optional(f"{ARCHIVES}/{ORDER}")
    if order is not None and not (isinstance(order, dict) and isinstance(order.get("names"), list)
                                  and all(isinstance(name, str) and name for name in order["names"])):
        plan.quarantine(f"{ARCHIVES}/{ORDER}", "invalid_workspace_order", order)
        sources.warnings.append("Invalid legacy workspace order")
    try:
        archive_paths = {f"{ARCHIVES}/{name}" for name in sources.names(ARCHIVES)
                         if name.endswith(".json") and name != ORDER}
    except (OSError, ValueError):
        archive_paths = set()
        plan.fence(plan.rows, "Legacy archive inventory unavailable")
    expected = {_archive_path(name) for name in plan.by_name}
    for path in sorted(archive_paths - expected):
        raw = sources.optional(path)
        if raw is not None:
            plan.quarantine(path, "unmapped_archive", raw)
    for name, wid in plan.by_name.items():
        row = plan.rows[wid]
        path = _archive_path(name)
        if path not in archive_paths:
            if names.count(name) != 1 or sum(item.casefold() == name.casefold() for item in names) != 1:
                plan.fence({wid}, "Workspace is absent or ambiguous and no archive was found")
            continue
        raw = sources.optional(path)
        if not _valid_archive(raw, path) or raw["name"] != name:
            plan.fence({wid}, "Legacy switch archive is invalid or ambiguous")
            if raw is not None:
                plan.quarantine(path, "invalid_archive", raw)
            if row["snapshot"] is not None:
                plan.quarantine(source, "fenced_global_recipe", row["snapshot"], workspace=wid)
                row["snapshot"] = None
            continue
        if raw["phase"] == "on" and not raw.get("chrome_cleanup_pending"):
            # Enabled archives are earlier historical recipes, not a new
            # authority for an already-open workspace.
            if names.count(name) != 1:
                plan.quarantine(path, "enabled_archive_recovery", raw)
                plan.fence({wid}, "Enabled archive has no unambiguous current workspace")
            continue
        row["desired"] = "parked"
        if row["snapshot"] is not None:
            plan.quarantine(source, "superseded_global_recipe", row["snapshot"], workspace=wid)
        archived = plan.recover_categories(raw["snapshot"], path, history, archive_owner=wid)
        row["snapshot"] = None
        if archived is not None:
            # Project with an isolated mapping: other names in an archive are
            # foreign data, never assigned to another workspace by this archive.
            isolated = _Plan({wid: name})
            row["snapshot"] = isolated.project(archived, path)[wid]
            plan.unassigned.extend(isolated.unassigned)
            for detail in isolated.rows[wid]["attention"]:
                plan.fence({wid}, detail)
        if raw["phase"] != "off" or raw.get("chrome_cleanup_pending"):
            row["transition"] = {"legacy_phase": raw["phase"], "source": path, "requires_review": True}
            plan.fence({wid}, "Interrupted legacy switch requires explicit reconciliation")
    plan.fence_cross_source_conflicts()
    return {"workspaces": plan.rows, "unassigned": plan.unassigned, "warnings": sources.warnings,
            "source_digests": sources.digests}
