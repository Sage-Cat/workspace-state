"""Park exact native windows even when their application recipe is unavailable."""
from __future__ import annotations

import time
import copy
from collections.abc import Callable

from . import desktop, lifecycle_force, lifecycle_kitty, operations, workspace_switch as switch
from .util import CommandError


def _boot() -> str:
    boot = operations.boot_id()
    if not isinstance(boot, str) or not boot or boot != boot.strip():
        raise CommandError("The current boot identity is unverified")
    return boot


def _inventory(shell: dict, name: str) -> tuple[dict, dict[int, dict], dict[int, dict]]:
    slot = switch._slot(shell, name)
    if slot["name"] != name or type(slot.get("index")) is not int:
        raise CommandError("The named workspace identity changed")
    if not isinstance(shell.get("windows"), list) or not isinstance(shell.get("other_windows"), list):
        raise CommandError("Complete native window inventory is required for forced parking")
    all_windows = [*shell["windows"], *shell["other_windows"]]
    if any(not isinstance(window, dict) or type(window.get("id")) is not int or window["id"] <= 0
           for window in all_windows):
        raise CommandError("Native window identities are unverified")
    native = {window["id"]: window for window in all_windows}
    if len(native) != len(all_windows):
        raise CommandError("Native window identities are ambiguous")
    blockers = slot.get("blockers")
    if (not isinstance(blockers, list) or len(blockers) != slot["blocking_windows"]
            or any(type(wid) is not int or wid not in native for wid in blockers)
            or len(set(blockers)) != len(blockers)):
        raise CommandError("GNOME did not identify all blocking windows")
    targets = {window["id"]: window for window in shell["windows"]
               if window.get("workspace") == slot["index"] and window.get("sticky") is not True}
    targets.update((wid, native[wid]) for wid in blockers)
    if any(window.get("workspace") != slot["index"] or window.get("sticky") is not False
           or window.get("desktop_icons") or type(window.get("pid")) is not int or window["pid"] <= 0
           for window in targets.values()):
        raise CommandError("A blocking window has no exclusive verified workspace identity")
    return slot, targets, native


def prepare(name: str, token: str) -> dict:
    """Record native identities independently of the recoverable app recipe."""
    shell = desktop.capture_shell()
    _, windows, _ = _inventory(shell, name)
    for window in windows.values():
        if lifecycle_kitty.matches(window):
            lifecycle_kitty.require_safe_close(shell, window)
    return {"name": name, "token": token, "epoch": shell["enable_epoch"],
            "boot_id": _boot(), "originals": switch._witness(windows),
            "close_safe_apps": [], "forced": True}


def _remaining(entry: dict, receipts: dict, *, slot_index: int | None = None) -> tuple[dict, dict, dict[int, dict]]:
    shell = desktop.capture_shell()
    slot, windows, native = _inventory(shell, entry["name"])
    if slot_index is not None and slot["index"] != slot_index:
        raise CommandError("Workspace index changed during forced parking")
    boot = _boot()
    saved_boot = entry.get("boot_id")
    if not isinstance(saved_boot, str) or not saved_boot or saved_boot != saved_boot.strip():
        raise CommandError("The recorded boot identity is unverified")
    if boot != saved_boot or shell["enable_epoch"] != entry["epoch"]:
        if windows or boot == saved_boot:
            raise CommandError("Workspace epoch or boot changed; no live window is authorized for forced parking")
        return shell, slot, windows

    originals = {int(wid): witness for wid, witness in entry["originals"].items()}
    # An associated dialog observed by an earlier attempt keeps its exact
    # witness in the operation journal even if the root has since disappeared.
    for receipt in receipts.values():
        witness = receipt.get("witness")
        if (receipt.get("action") == "close" and receipt.get("epoch") == entry["epoch"]
                and receipt.get("boot_id") == boot and isinstance(witness, dict)):
            originals.setdefault(witness["id"], witness)
    for wid, original in originals.items():
        if wid in native and (wid not in windows or native[wid].get("pid") != original.get("pid")):
            raise CommandError("An original window changed identity or moved to another workspace")
    for wid, window in windows.items():
        if wid in originals:
            continue
        # Only a transient explicitly descended from a journaled original may
        # have appeared because of a close request, such as a save prompt.
        seen = {wid}
        parent = window.get("transient_for")
        while type(parent) is int and parent in windows and parent not in seen and parent not in originals:
            seen.add(parent)
            parent = windows[parent].get("transient_for")
        if type(parent) is not int or parent not in originals:
            raise CommandError("A new unassociated window appeared during forced parking")
    return shell, slot, windows


def _witness(window: dict) -> dict:
    return {key: window[key] for key in ("id", "pid", "workspace")}


def _descends_from(native: dict[int, dict], wid: int, root: int) -> bool:
    seen = set()
    while wid in native and wid not in seen:
        if wid == root:
            return True
        seen.add(wid)
        wid = native[wid].get("transient_for")
        if type(wid) is not int:
            break
    return False


def recovery_receipts(entry: dict, receipts: dict, snapshot: dict) -> tuple[dict, dict]:
    """Reconcile an interrupted forced park without closing or launching anything.

    Native absence and resource release are separate evidence. Only a complete
    same-session recipe with exact original witnesses can authorize reopening.
    """
    from . import lifecycle_session, storage

    if not entry.get("forced"):
        raise CommandError("Recovery requires an interrupted forced parking journal")
    saved = lifecycle_session._identify(copy.deepcopy(snapshot))
    storage.validate(saved)
    records = {item["_native_id"]: item["_lifecycle_id"] for item in switch._records(saved)}
    if any(wid <= 0 for wid in records):
        raise CommandError("Interrupted parking has no exact native recipe")
    shell, _, windows = _remaining(entry, receipts)
    if entry["boot_id"] != _boot() or entry["epoch"] != shell["enable_epoch"]:
        raise CommandError("Interrupted parking recovery requires the original compositor session")
    native = switch._everything(shell)
    originals = copy.deepcopy(entry["originals"])
    matching = {}
    normalized = {}
    for key, receipt in receipts.items():
        if receipt.get("action") != "close":
            normalized[key] = copy.deepcopy(receipt)
            continue
        if receipt.get("boot_id") != entry["boot_id"] or receipt.get("epoch") != entry["epoch"]:
            raise CommandError("An interrupted close receipt belongs to another session")
        witness = receipt.get("witness")
        if witness is None:
            wid = next((wid for wid, item_id in records.items() if item_id == key), None)
            if wid is None or str(wid) not in originals:
                raise CommandError("Interrupted close receipt has no exact native witness")
            witness = {"id": wid, **originals[str(wid)]}
        wid = witness.get("id")
        if wid not in records or type(witness.get("pid")) is not int or witness["pid"] <= 0:
            raise CommandError("Interrupted close receipt does not match an archived window")
        if key not in {records[wid], f"forced-window-{wid}"} or wid in matching:
            raise CommandError("Interrupted close receipts are ambiguous")
        original = {field: witness[field] for field in ("pid", "workspace")}
        if str(wid) in originals and originals[str(wid)]["pid"] != original["pid"]:
            raise CommandError("Interrupted close witness identity changed")
        originals.setdefault(str(wid), original)
        matching[wid] = {**copy.deepcopy(receipt), "witness": witness}
    if set(originals) != set(map(str, records)) or set(windows) - records.keys():
        raise CommandError("Interrupted parking recipe does not cover the complete original workspace")
    for wid, item_id in records.items():
        original = originals[str(wid)]
        if wid in native and (wid not in windows or native[wid]["pid"] != original["pid"]):
            raise CommandError("An original window moved or changed identity")
        receipt = matching.get(wid)
        scope = lifecycle_force.receipt_scope(receipt) if receipt else None
        if scope is not None and receipt["method"] != "scope-close":
            lifecycle_force.require_empty(scope)
            if wid in native:
                raise CommandError("An earlier escalation cannot be verified against the live original")
        if wid in native:
            # An unchanged surviving window is adopted by the scoped provider.
            continue
        if not receipt:
            raise CommandError("A missing original has no interrupted close receipt")
        if scope is not None and receipt["method"] == "scope-close":
            try:
                lifecycle_force.require_empty(scope)
                receipt.pop("scope_outcome", None)
            except CommandError:
                if not lifecycle_force.shared_scope_retained(receipt["witness"], scope, shell):
                    raise
                receipt["scope_outcome"] = "shared-retained"
        normalized[item_id] = {**receipt, "state": "verified"}
    return originals, normalized


def close(entry: dict, *, before_effect: Callable[[], None], record: Callable[[str, dict], None],
          receipts: dict | None = None) -> None:
    """Request normal closes, then escalate only verified exclusive applications.

    The caller has durably published its best available checkpoint and native
    witnesses. These receipts do not assert that a killed window can be restored.
    """
    if not entry.get("forced"):
        raise CommandError("Forced parking has no native transition journal")
    journal = dict(receipts or {})
    shell, slot, _ = _remaining(entry, journal)
    slot_index = slot["index"]

    def current():
        return _remaining(entry, journal, slot_index=slot_index)

    def inventory() -> dict:
        return current()[0]

    def write(key: str, state: str, witness: dict, fields: dict, **extra) -> None:
        receipt = {"action": "close", "state": state, "epoch": entry["epoch"],
                   "boot_id": entry["boot_id"], "witness": witness, **fields, **extra}
        record(key, receipt)
        journal[key] = receipt

    def fields_for(prior: dict) -> dict:
        if prior.get("method") == "process-kill":
            return {"method": "process-kill", "force_process": prior["force_process"]}
        scope = lifecycle_force.receipt_scope(prior)
        if scope is None:
            return {}
        field = "viber_scope" if prior["method"] == "viber-sigkill" else "force_scope"
        fields = {"method": prior["method"], field: scope}
        if prior.get("scope_outcome") == "shared-retained" and prior["method"] == "scope-close":
            fields["scope_outcome"] = "shared-retained"
        return fields

    def scope_for(fields: dict) -> dict | None:
        return fields.get("force_scope", fields.get("viber_scope"))

    def key_for(wid: int) -> str:
        return next((key for key, receipt in journal.items()
                     if receipt.get("action") == "close" and (receipt.get("witness") or {}).get("id") == wid),
                    f"forced-window-{wid}")

    def escalate(key: str, witness: dict, fields: dict) -> None:
        prepared = scope_for(fields)
        if prepared is None:
            raise CommandError("No exclusive pre-close scope to escalate")
        # Check every receipt in this group, including when this window
        # already has a prepared scope from an interrupted operation.
        lifecycle_force.check_scope_history(prepared, journal, members=False)

        def record_scope(scope: dict) -> None:
            lifecycle_force.check_scope_history(scope, journal)
            prior_scope = scope_for(fields)
            if prior_scope and (prior_scope.get("group"), prior_scope.get("boot_id")) != (scope.get("group"), scope.get("boot_id")):
                lifecycle_force.require_empty(prior_scope)
            fields.pop("viber_scope", None)
            fields.update(method="scope-sigkill", force_scope=scope)
            write(key, "requested", witness, fields)

        def guarded_effect() -> None:
            before_effect()
            live_shell, _, live_windows = current()
            live = live_windows.get(witness["id"])
            if live is not None and lifecycle_kitty.matches(live):
                lifecycle_kitty.require_safe_close(live_shell, live)

        lifecycle_force.force_close(witness, inventory=inventory, before_effect=guarded_effect,
                                    record_scope=record_scope, prepared_scope=scope_for(fields))

    def attempt(window: dict) -> None:
        wid = window["id"]
        witness = _witness(window)
        key = key_for(wid)
        fields = fields_for(journal.get(key, {}))
        if fields.get("method") == "process-kill":
            fields = {}  # A window that survived is proven again from scratch.
        try:
            if fields and fields["method"] != "scope-close":
                raise CommandError("An earlier application escalation is unresolved; do not signal its scope again")
            # Preserve an earlier shared-retained outcome during any retry.
            # Only an observed empty scope can retire that fence.
            if lifecycle_kitty.matches(window):
                live_shell, _, live_windows = current()
                live = live_windows.get(wid)
                if live is not None:
                    lifecycle_kitty.require_safe_close(live_shell, live)
            if not fields:
                try:
                    scope = lifecycle_force.prepare_scope(witness, inventory=inventory)
                    lifecycle_force.check_scope_history(scope, journal)
                except (OSError, RuntimeError, ValueError):
                    scope = None  # A shared/unknown process can still close one native Wayland window.
                if scope is not None:
                    fields = {"method": "scope-close", "force_scope": scope}
            write(key, "requested", witness, fields)
            before_effect()
            now, _, windows = current()
            live = windows.get(wid)
            if live is None:
                return
            if lifecycle_kitty.matches(live):
                lifecycle_kitty.require_safe_close(now, live)
            all_windows = switch._everything(now)
            family = {member for member in all_windows if _descends_from(all_windows, member, wid)}
            if family - windows.keys():
                raise CommandError("This window has a transient on another workspace")
            x11 = switch._x11(live)
            if x11 and any(other.get("pid") == live["pid"] and other["id"] not in windows
                           for other in all_windows.values()):
                raise CommandError("An X11 window shares its client with another workspace")
            refusal = None
            try:
                desktop.close_window(wid, workspace=slot_index, name=entry["name"], pid=witness["pid"],
                                     epoch=entry["epoch"], allow_x11=x11, allow_transient=True)
            except CommandError as error:
                # A save dialog or a non-closable window can make GNOME refuse
                # the native request. Recheck the journal before escalation.
                refusal = str(error)
                current()
            else:
                deadline = time.monotonic() + switch.CLOSE_WAIT_SECONDS
                while wid in current()[2] and time.monotonic() < deadline:
                    time.sleep(.1)
            if wid in current()[2]:
                try:
                    if fields:
                        escalate(key, witness, fields)
                    else:
                        closing = lambda: set(current()[2])
                        try:
                            proof = lifecycle_force.prepare_process(witness, inventory=inventory, closing=closing)
                        except (OSError, RuntimeError, ValueError) as error:
                            raise CommandError(f"no exclusive pre-close scope to escalate; {error}") from error
                        fields = {"method": "process-kill", "force_process": proof}
                        write(key, "requested", witness, fields)
                        lifecycle_force.kill_process(witness, proof, inventory=inventory, closing=closing,
                                                     before_effect=before_effect)
                except (OSError, RuntimeError, ValueError) as error:
                    raise CommandError(f"{refusal or 'Native close did not finish'}; {error}") from error
                deadline = time.monotonic() + switch.CLOSE_WAIT_SECONDS
                while wid in current()[2] and time.monotonic() < deadline:
                    time.sleep(.1)
            if wid in current()[2]:
                raise CommandError("The target window remains open after forced parking")
            # A prepared scope can still own another target window. Its tray
            # processes are verified or stopped only after every native close.
            if not scope_for(fields):
                write(key, "verified", witness, fields)
        except (OSError, RuntimeError, ValueError) as error:
            write(key, "failed", witness, fields, detail=str(error))
            raise

    attempted = set()
    failures = []
    while True:
        shell, slot, windows = current()
        pending = [window for wid, window in windows.items() if wid not in attempted]
        if not pending:
            break
        if len(attempted) >= len(entry["originals"]) + 32:
            raise CommandError("Too many new dialogs appeared during forced parking")
        # Address existing dialogs before roots: GNOME may refuse other
        # native deletes until that exclusive process has been closed.
        blockers = set(slot["blockers"])
        window = min(pending, key=lambda item: (item["id"] not in blockers, item["id"]))
        attempted.add(window["id"])
        try:
            attempt(window)
        except (OSError, RuntimeError, ValueError) as error:
            failures.append(str(error))
    if windows:
        raise CommandError(failures[-1] if failures else "Some target windows could not be closed")

    # All target windows are absent. A previously captured exclusive scope
    # may still contain a tray process. Its already-authorized identities can
    # be stopped once; an interrupted SIGKILL is verified without replay.
    scopes = {}
    for key, prior in list(journal.items()):
        fields = fields_for(prior)
        scope = scope_for(fields)
        if not scope:
            continue
        scopes.setdefault((scope["boot_id"], scope["group"]), []).append((key, prior.get("witness"), fields))
    for group in scopes.values():
        # A prior uncertain SIGKILL is never replayed merely because another
        # window from its group only had a native close receipt. Otherwise use
        # the latest verified pre-close population for the first escalation.
        key, witness, fields = next((item for item in reversed(group) if item[2]["method"] != "scope-close"), group[-1])
        try:
            lifecycle_force.require_empty(scope_for(fields))
        except CommandError:
            if fields["method"] != "scope-close" or not isinstance(witness, dict):
                raise
            try:
                live_shell, _, _ = current()
                if (live_shell["enable_epoch"] == entry["epoch"] and _boot() == entry["boot_id"]
                        and lifecycle_force.shared_scope_retained(witness, scope_for(fields), live_shell)):
                    for member_key, member_witness, member_fields in group:
                        if isinstance(member_witness, dict):
                            write(member_key, "verified", member_witness,
                                  {**member_fields, "scope_outcome": "shared-retained"})
                    continue
                if any(member_fields.get("scope_outcome") == "shared-retained"
                       for _, _, member_fields in group):
                    raise CommandError("Earlier retained shared scope cannot be escalated automatically")
                escalate(key, witness, fields)
                lifecycle_force.require_empty(scope_for(fields))
            except (OSError, RuntimeError, ValueError) as error:
                write(key, "failed", witness, fields, detail=str(error))
                raise
        for member_key, member_witness, member_fields in group:
            if isinstance(member_witness, dict):
                member_fields.pop("scope_outcome", None)
                write(member_key, "verified", member_witness, member_fields)
    shell, _, windows = current()
    if windows:
        raise CommandError("New windows appeared during forced parking")
    # A native close can finish just before a failed/interrupted receipt was
    # written. Retire only its exact same-epoch witness, after a complete
    # inventory disproves a surviving window anywhere on the desktop.
    if shell["enable_epoch"] == entry["epoch"] and _boot() == entry["boot_id"]:
        native = switch._everything(shell)
        for key, prior in list(journal.items()):
            witness = prior.get("witness")
            if (prior.get("action") == "close" and prior.get("state") in {"requested", "failed"}
                    and prior.get("epoch") == entry["epoch"] and prior.get("boot_id") == entry["boot_id"]
                    and not scope_for(fields_for(prior)) and isinstance(witness, dict)
                    and type(witness.get("id")) is int and witness["id"] > 0
                    and type(witness.get("pid")) is int and witness["pid"] > 0
                    and witness["id"] not in native):
                write(key, "verified", witness, fields_for(prior))
