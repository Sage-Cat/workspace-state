"""Private, independently recoverable workspace lifecycle records.

A checkpoint is immutable and addressed by its content digest. Only the small
state record is replaced on a transition; a corrupt state never authorizes a
restore from an older checkpoint. Callers hold the desktop operation lock for
all writes, and revisions detect accidental stale writes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime, timezone
import copy
import base64
import hashlib
import json
import os
import re
import stat
import tomllib

from . import checkpoint, storage
from .util import CommandError, atomic_json, data_home, environment_path

SCHEMA = 1
STATES = frozenset({"active", "background", "parked"})
OBSERVED = STATES | {"partial", "unknown"}
PHASES = frozenset({"idle", "parking", "opening", "prioritizing"})
ID = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z")
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
HISTORY_LIMIT = 8


class StateError(CommandError):
    """An absent, invalid or stale record is not authority for an effect."""


@dataclass(frozen=True)
class Workspace:
    id: str
    name: str
    background_cpu_weight: int = 20
    active_cpu_weight: int = 100
    background_io_weight: int | None = None
    active_io_weight: int | None = None
    close_safe_apps: tuple[str, ...] = ()
    external_app_ids: tuple[str, ...] = ()
    external_stop_argv: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class Application:
    id: str
    workspace: str
    argv: tuple[str, ...]
    stateless: bool = False
    restart_on_failure: bool = False
    headless: bool = True


@dataclass(frozen=True)
class Configuration:
    workspaces: dict[str, Workspace]
    profiles: dict[str, dict[str, str]]
    applications: dict[str, Application]
    enabled: bool = False
    compact_workspaces: bool = False
    singleton_owners: dict[str, str] = field(default_factory=dict)

    def workspace(self, identifier: str) -> Workspace:
        try:
            return self.workspaces[identifier]
        except KeyError as error:
            raise StateError(f"unknown workspace ID {identifier!r}") from error


def config_path() -> Path:
    base = environment_path("XDG_CONFIG_HOME", Path.home() / ".config")
    return base / "workspace-state" / "lifecycle.toml"


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise StateError("workspace, application and profile IDs must be lowercase identifiers")
    return value


def _weight(value: object, *, optional: bool = False) -> int | None:
    if optional and value is None:
        return None
    if type(value) is not int or not 1 <= value <= 10000:
        raise StateError("resource weights must be integers between 1 and 10000")
    return value


def external_window_ids(shell: dict, slot: dict | None, aliases: tuple[str, ...]) -> set[int]:
    """Exact native identities in one slot, including non-regular windows."""
    if not aliases or slot is None:
        return set()
    return {window["id"] for window in [*shell.get("windows", []), *shell.get("other_windows", [])]
            if window.get("workspace") == slot["index"] and type(window.get("id")) is int
            and any(isinstance(value := window.get(key), str) and value.casefold() in aliases
                    for key in ("app_id", "wm_class"))}


def load_config(path: Path | None = None) -> Configuration:
    path = path or config_path()
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise StateError("lifecycle configuration must be owned by the user and protected against other writers")
            document = tomllib.load(stream)
    except (OSError, ValueError) as error:
        raise StateError(f"cannot read lifecycle configuration: {error}") from error
    if (document.get("version") != SCHEMA or type(document.get("enabled", False)) is not bool
            or type(document.get("compact_workspaces", False)) is not bool):
        raise StateError("unsupported lifecycle configuration version or enabled flag")
    compact = document.get("compact_workspaces", False)
    rows = document.get("workspaces")
    if not isinstance(rows, dict) or not rows:
        raise StateError("configure at least one persistent workspace")
    workspaces = {}
    names = set()
    for identifier, row in rows.items():
        _identifier(identifier)
        if not isinstance(row, dict):
            raise StateError(f"invalid workspace {identifier}")
        name = row.get("name")
        if (not isinstance(name, str) or not name.strip() or name != name.strip()
                or any(ord(char) < 32 for char in name) or name.casefold() in names):
            raise StateError("workspace names must be nonempty and unique")
        names.add(name.casefold())
        safe_apps = row.get("close_safe_apps", [])
        if (not isinstance(safe_apps, list) or any(not isinstance(item, str) or not ID.fullmatch(item)
                                                   for item in safe_apps)
                or len(set(safe_apps)) != len(safe_apps)):
            raise StateError(f"workspace {identifier} has invalid close-safe application IDs")
        external_apps = row.get("external_app_ids", [])
        if (not isinstance(external_apps, list) or any(not isinstance(item, str)
                or not re.fullmatch(r"[A-Za-z0-9._+-]{1,128}", item) for item in external_apps)
                or len({item.casefold() for item in external_apps}) != len(external_apps)):
            raise StateError(f"workspace {identifier} has invalid external native application IDs")
        stop_argv = row.get("external_stop_argv", {})
        if (not isinstance(stop_argv, dict) or len({alias.casefold() for alias in stop_argv}) != len(stop_argv)
                or any(alias.casefold() not in {item.casefold() for item in external_apps}
                       or not isinstance(argv, list) or not argv or any(
                           not isinstance(arg, str) or not arg or "\0" in arg for arg in argv)
                       or not Path(argv[0]).is_absolute() for alias, argv in stop_argv.items())):
            raise StateError(f"workspace {identifier} has invalid external stop arguments")
        background_io = _weight(row.get("background_io_weight"), optional=True)
        active_io = _weight(row.get("active_io_weight"), optional=True)
        if background_io is not None or active_io is not None:
            background_io = 20 if background_io is None else background_io
            active_io = 100 if active_io is None else active_io
        workspaces[identifier] = Workspace(
            identifier, name, _weight(row.get("background_cpu_weight", 20)),
            _weight(row.get("active_cpu_weight", 100)),
            background_io, active_io,
            tuple(safe_apps),
            tuple(item.casefold() for item in external_apps),
            tuple((alias.casefold(), tuple(argv)) for alias, argv in stop_argv.items()),
        )
    profiles = document.get("profiles", {})
    if not isinstance(profiles, dict):
        raise StateError("invalid lifecycle profiles")
    for identifier, mapping in profiles.items():
        _identifier(identifier)
        if (not isinstance(mapping, dict) or set(mapping) != set(workspaces)
                or any(not isinstance(value, str) or value not in STATES for value in mapping.values())):
            raise StateError(f"profile {identifier} must specify a valid state for every workspace ID")
        if compact and all(value == "parked" for value in mapping.values()):
            raise StateError(f"compact profile {identifier} must retain at least one workspace")
    applications = {}
    configured_apps = document.get("applications", {})
    if not isinstance(configured_apps, dict):
        raise StateError("invalid managed applications section")
    for identifier, row in configured_apps.items():
        _identifier(identifier)
        if not isinstance(row, dict) or row.get("workspace") not in workspaces:
            raise StateError(f"application {identifier} has no configured workspace")
        argv = row.get("argv")
        if (not isinstance(argv, list) or not argv or not all(isinstance(item, str) and item and "\0" not in item for item in argv)
                or not Path(argv[0]).is_absolute()):
            raise StateError(f"application {identifier} needs an explicit absolute executable and argument array")
        stateless = row.get("stateless", False)
        restart = row.get("restart_on_failure", False)
        if (type(stateless) is not bool or restart is not False or row.get("headless") is not True):
            raise StateError(f"application {identifier} has an invalid stop/restart policy")
        applications[identifier] = Application(identifier, row["workspace"], tuple(argv), stateless, restart)
    singleton_owners = document.get("singleton_owners", {})
    if not isinstance(singleton_owners, dict):
        raise StateError("invalid shared singleton application owners")
    if singleton_owners:
        from .social_apps import APP_BY_ID
        if any(app not in APP_BY_ID or APP_BY_ID[app].independent_windows
               or not isinstance(owner, str) or owner not in workspaces
               for app, owner in singleton_owners.items()):
            raise StateError("singleton owners must map built-in shared applications to configured workspace IDs")
    return Configuration(workspaces, profiles, applications, document.get("enabled", False), compact, singleton_owners)


def configured() -> bool:
    """A malformed existing config must fail closed, even for legacy commands."""
    path = config_path()
    if not path.exists() and not path.is_symlink():
        # Removing the configuration must not silently re-enable the legacy
        # global owner while independent workspace intent still exists.
        root = data_home() / "lifecycle"
        if root.exists() or root.is_symlink():
            raise StateError("lifecycle state exists but its configuration is missing; restoration is fenced")
        return False
    return load_config(path).enabled


def _private_directory(path: Path, *, create: bool = True) -> None:
    if not path.exists() and create:
        if not path.parent.exists():
            _private_directory(path.parent)
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StateError(f"lifecycle state directory is not private: {path.name}")


def _read_private(path: Path) -> dict:
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate lifecycle record key")
            value[key] = item
        return value
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_size > 32 * 1024 * 1024):
                raise StateError(f"lifecycle state file is not private: {path.name}")
            value = json.load(stream, object_pairs_hook=unique)
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as error:
        raise StateError(f"unreadable lifecycle record: {path.name}") from error
    if not isinstance(value, dict):
        raise StateError(f"invalid lifecycle record: {path.name}")
    return value


def _encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def recipe_digest(snapshot: dict) -> str:
    return hashlib.sha256(_encode(snapshot)).hexdigest()


def initial_state(workspace: Workspace, *, desired: str = "active") -> dict:
    if desired not in STATES:
        raise StateError("invalid desired state")
    return {"version": SCHEMA, "id": workspace.id, "name": workspace.name, "revision": 0,
            "desired": desired, "observed": "unknown", "phase": "idle", "checkpoint": None,
            "last_good": None, "transition": None, "receipts": {}, "runtime": {}, "attention": []}


def _validate_state(workspace: Workspace, state: dict) -> None:
    if (state.get("version") != SCHEMA or state.get("id") != workspace.id
            or state.get("name") != workspace.name
            or type(state.get("revision")) is not int or state["revision"] < 0
            or not isinstance(state.get("desired"), str) or state["desired"] not in STATES
            or not isinstance(state.get("observed"), str) or state["observed"] not in OBSERVED
            or not isinstance(state.get("phase"), str) or state["phase"] not in PHASES
            or not isinstance(state.get("receipts"), dict) or not isinstance(state.get("runtime"), dict)
            or not isinstance(state.get("attention"), list)
            or any(not isinstance(item, str) for item in state["attention"])):
        raise StateError(f"invalid lifecycle state for {workspace.id}; automatic restoration is fenced")
    for field in ("checkpoint", "last_good"):
        digest = state.get(field)
        if digest is not None and (not isinstance(digest, str) or not DIGEST.fullmatch(digest)):
            raise StateError(f"invalid {field} reference for {workspace.id}")
    checkpoint_attention = state.get("checkpoint_attention", [])
    if not isinstance(checkpoint_attention, list) or any(not isinstance(item, str) for item in checkpoint_attention):
        raise StateError(f"invalid checkpoint attention for {workspace.id}")
    recovery_attention = state.get("recovery_attention", [])
    if not isinstance(recovery_attention, list) or any(not isinstance(item, str) for item in recovery_attention):
        raise StateError(f"invalid recovery attention for {workspace.id}")
    pinned = state.get("recovery_checkpoints", [])
    if (not isinstance(pinned, list)
            or any(not isinstance(digest, str) or not DIGEST.fullmatch(digest) for digest in pinned)
            or len(set(pinned)) != len(pinned)):
        raise StateError(f"invalid recovery checkpoint references for {workspace.id}")
    transition = state.get("transition")
    if transition is not None and (not isinstance(transition, dict) or not isinstance(transition.get("token"), str)
                                   or not transition["token"]):
        raise StateError(f"invalid transition journal for {workspace.id}")
    if state["phase"] != "idle" and transition is None:
        raise StateError(f"missing transition journal for {workspace.id}")
    if any(not isinstance(key, str) or not isinstance(receipt, dict)
           for key, receipt in state["receipts"].items()):
        raise StateError(f"invalid operation receipt for {workspace.id}")
    if not isinstance(state.get("retained_conversations", {}), dict):
        raise StateError(f"invalid retained conversation references for {workspace.id}")
    if any(not isinstance(key, str) or not isinstance(receipt, dict)
           or receipt.get("workspace") != workspace.id or receipt.get("application") != key
           for key, receipt in state["runtime"].items()):
        raise StateError(f"invalid runtime receipt for {workspace.id}")
    if (state["phase"] == "parking" or transition and "originals" in transition) and (not isinstance(transition.get("originals"), dict)
            or not isinstance(transition.get("epoch"), str) or not isinstance(transition.get("boot_id"), str)
            or transition.get("name") != workspace.name or not isinstance(transition.get("close_safe_apps"), list)
            or any(not isinstance(item, str) for item in transition["close_safe_apps"])):
        raise StateError(f"invalid parking journal for {workspace.id}")
    for witnesses in (state.get("checkpoint_windows", {}), (transition or {}).get("originals", {})):
        if not isinstance(witnesses, dict) or any(
                not isinstance(key, str) or not key.isdecimal() or not isinstance(value, dict)
                or type(value.get("pid")) is not int or value["pid"] <= 0
                or type(value.get("workspace")) is not int for key, value in witnesses.items()):
            raise StateError(f"invalid window witnesses for {workspace.id}")
    for receipt in state["receipts"].values():
        witness = receipt.get("witness")
        if witness is not None and (not isinstance(witness, dict) or any(
                type(witness.get(key)) is not int for key in ("id", "pid", "workspace"))):
            raise StateError(f"invalid operation window witness for {workspace.id}")
    external_stops = state.get("external_stop_receipts", {})
    if not isinstance(external_stops, dict) or any(
            not isinstance(alias, str) or not isinstance(receipt, dict)
            or receipt.get("state") not in {"requested", "verified", "failed"}
            or any(not isinstance(receipt.get(key), str) or not receipt[key] for key in ("boot_id", "epoch", "cgroup"))
            or any(type(receipt.get(key)) is not int or receipt[key] <= 0 for key in ("window_id", "pid", "start_ticks"))
            or not isinstance(receipt.get("executable"), list) or len(receipt["executable"]) != 2
            or any(type(value) is not int or value < 0 for value in receipt["executable"])
            for alias, receipt in external_stops.items()):
        raise StateError(f"invalid external stop receipt for {workspace.id}")
    recovery_boot = state.get("external_stop_recovery_boot")
    if recovery_boot is not None and (not isinstance(recovery_boot, str) or not recovery_boot or recovery_boot != recovery_boot.strip()):
        raise StateError(f"invalid external stop recovery fence for {workspace.id}")
    if not isinstance(state.get("trusted_tmux", {}), dict) or any(
            not isinstance(name, str) or not isinstance(identity, dict)
            for name, identity in state.get("trusted_tmux", {}).items()):
        raise StateError(f"invalid tmux receipts for {workspace.id}")
    if state["observed"] == "parked" and state["phase"] == "idle" and state["desired"] != "parked":
        raise StateError(f"inconsistent parked state for {workspace.id}")


class Store:
    def __init__(self, root: Path | None = None):
        self.root = root if root is not None else data_home() / "lifecycle"

    def _workspace_dir(self, workspace: Workspace) -> Path:
        return self.root / _identifier(workspace.id)

    def _state_path(self, workspace: Workspace) -> Path:
        return self._workspace_dir(workspace) / "state.json"

    def read(self, workspace: Workspace) -> dict:
        try:
            _private_directory(self.root, create=False)
            _private_directory(self._workspace_dir(workspace), create=False)
            state = _read_private(self._state_path(workspace))
        except FileNotFoundError as error:
            raise StateError(f"workspace {workspace.id} has not been initialized; restoration is fenced") from error
        _validate_state(workspace, state)
        return state

    def exists(self, workspace: Workspace) -> bool:
        path = self._state_path(workspace)
        return path.exists() or path.is_symlink()

    def write(self, workspace: Workspace, state: dict) -> dict:
        _validate_state(workspace, state)
        path = self._state_path(workspace)
        _private_directory(self.root)
        _private_directory(path.parent)
        if self.exists(workspace):
            current = self.read(workspace)
            if current["revision"] != state["revision"]:
                raise StateError(f"stale lifecycle state for {workspace.id}")
        elif state["revision"] != 0:
            raise StateError(f"missing previous lifecycle state for {workspace.id}")
        value = copy.deepcopy(state)
        value["revision"] += 1
        value["updated_at"] = datetime.now(timezone.utc).isoformat()
        atomic_json(path, value)
        return value

    def _checkpoint_path(self, workspace: Workspace, digest: str) -> Path:
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise StateError("invalid checkpoint content address")
        return self._workspace_dir(workspace) / "checkpoints" / f"{digest}.json"

    def recipe(self, workspace: Workspace, state: dict, *, last_good: bool = False) -> dict:
        _validate_state(workspace, state)
        digest = state.get("last_good" if last_good else "checkpoint")
        if digest is None:
            raise StateError(f"no verified checkpoint for {workspace.id}")
        try:
            _private_directory(self.root, create=False)
            _private_directory(self._workspace_dir(workspace), create=False)
            _private_directory(self._checkpoint_path(workspace, digest).parent, create=False)
            document = _read_private(self._checkpoint_path(workspace, digest))
        except FileNotFoundError as error:
            raise StateError(f"missing checkpoint for {workspace.id}") from error
        if (document.get("version") != SCHEMA or document.get("id") != workspace.id
                or document.get("digest") != digest or not isinstance(document.get("snapshot"), dict)
                or recipe_digest(document["snapshot"]) != digest):
            raise StateError(f"checkpoint integrity validation failed for {workspace.id}")
        snapshot = checkpoint.migrate(document["snapshot"])
        storage.validate(snapshot)
        return snapshot

    def history(self, workspace: Workspace) -> list[dict]:
        directory = self._workspace_dir(workspace) / "checkpoints"
        try:
            pinned = set(self.read(workspace).get("recovery_checkpoints", []))
        except (OSError, ValueError, RuntimeError):
            # Even damaged intent must allow inspection of independent generations.
            pinned = set()
        digests = {path.stem for path in directory.glob("*.json") if DIGEST.fullmatch(path.stem)} | pinned
        rows = []
        for digest in sorted(digests):
            state = initial_state(workspace)
            state["checkpoint"] = digest
            row = {"digest": digest, "pinned": digest in pinned}
            try:
                snapshot = self.recipe(workspace, state)
                row.update(valid=True, created_at=snapshot.get("created_at"))
            except (OSError, ValueError, RuntimeError):
                row["valid"] = False
            rows.append(row)
        return rows

    def recover(self, workspace: Workspace, digest: str) -> dict:
        """Explicit recovery is always parked; an old intent is never guessed."""
        state = initial_state(workspace, desired="parked")
        state["checkpoint"] = digest
        self.recipe(workspace, state)
        path = self._state_path(workspace)
        if self.exists(workspace):
            try:
                current = self.read(workspace)
            except StateError:
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                    with os.fdopen(fd, "rb") as stream:
                        info = os.fstat(stream.fileno())
                        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                                or info.st_mode & 0o077 or info.st_size > 32 * 1024 * 1024):
                            raise StateError("unreadable private state cannot be safely backed up")
                        raw = stream.read()
                except OSError as error:
                    raise StateError("unreadable state cannot be safely backed up") from error
                recovery = path.with_name("damaged-" + hashlib.sha256(raw).hexdigest() + ".json")
                atomic_json(recovery, {"version": SCHEMA, "data_base64": base64.b64encode(raw).decode("ascii")})
                state["revision"] = 1
                state["migration_blocked"] = True
                # The damaged intent cannot tell us which generations were
                # pinned. Keep every existing content address for inspection.
                state["recovery_checkpoints"] = [row["digest"] for row in self.history(workspace)]
                state["attention"] = ["Damaged intent was retained; explicitly review the parked workspace before activation"]
                if workspace.external_stop_argv or b'"external_stop_receipts"' in raw or b'"external_stop_recovery_boot"' in raw:
                    # A damaged intent cannot prove that an already requested
                    # external shutdown completed in this boot.
                    from .operations import boot_id
                    state["external_stop_recovery_boot"] = boot_id()
                    if not state["external_stop_recovery_boot"]:
                        raise StateError("current boot identity is unavailable; external stop recovery is fenced")
                atomic_json(path, state)
                return state
            if current["runtime"]:
                raise StateError("owned runtime must be resolved before checkpoint recovery")
            if current["phase"] != "idle":
                archived = path.with_name("interrupted-" + recipe_digest(current) + ".json")
                atomic_json(archived, current)
                state["migration_blocked"] = True
            # Preserve the existing intent and previous reference for inspection.
            state["revision"] = current["revision"]
            for field in ("migration", "migration_blocked", "retained_conversations", "retired_runtime",
                          "checkpoint_attention", "recovery_attention", "recovery_checkpoints",
                          "external_stop_receipts", "external_stop_recovery_boot"):
                if field in current and field != "migration_blocked":
                    state[field] = current[field]
            if current.get("migration_blocked"):
                state["migration_blocked"] = True
            for candidate in (current.get("checkpoint"), current.get("last_good")):
                if candidate:
                    try:
                        self.recipe(workspace, {**current, "checkpoint": candidate})
                    except (OSError, ValueError, RuntimeError):
                        continue
                    state["last_good"] = candidate
                    break
            state["attention"] = ["Recovered an explicit generation; workspace remains fenced until activation"]
        return self.write(workspace, state)

    def publish(self, workspace: Workspace, state: dict, snapshot: dict) -> dict:
        """Publish a complete verified recipe before changing its state pointer."""
        _validate_state(workspace, state)
        if snapshot.get("capture_errors") or snapshot.get("capture_warnings"):
            raise StateError("an incomplete capture cannot be published as a workspace checkpoint")
        snapshot = checkpoint.migrate(snapshot)
        storage.validate(snapshot)
        digest = recipe_digest(snapshot)
        old = state.get("checkpoint")
        previous = None
        if old is not None:
            # Never turn an unreadable checkpoint into an implicitly accepted loss.
            previous = self.recipe(workspace, state)
        state = copy.deepcopy(state)
        # Native CLI conversation identities belong to the saved work, even
        # when a subsequent verified capture contains the restored empty shell.
        # These references are for explicit manual recovery only.
        from .conversations import identity, record
        retained = state.setdefault("retained_conversations", {})
        for recipe in (previous, snapshot):
            for session in (recipe or {}).get("sessions", []):
                for window in session.get("windows", []):
                    for pane in window.get("panes", []):
                        if (found := identity(pane)) is not None:
                            key = found[0] + ":" + found[1]
                            retained[key] = {"conversation": record(pane), "session": session["name"],
                                             "window": window["index"], "pane": pane["index"], "cwd": pane["cwd"]}
        # A new capture time alone must not rotate distinct generations out of history.
        if old == digest or (previous is not None
                             and {**previous, "created_at": None} == {**snapshot, "created_at": None}):
            return self.write(workspace, state)
        directory = self._checkpoint_path(workspace, digest).parent
        _private_directory(self.root)
        _private_directory(directory.parent)
        _private_directory(directory)
        target = directory / f"{digest}.json"
        if not target.exists():
            atomic_json(target, {"version": SCHEMA, "id": workspace.id, "digest": digest, "snapshot": snapshot})
        value = copy.deepcopy(state)
        value["checkpoint"] = digest
        if old is not None:
            value["last_good"] = old
        # Verify the exact durable bytes before any external effect may use them.
        self.recipe(workspace, value)
        result = self.write(workspace, value)
        try:
            self._prune(workspace, result)
        except OSError:
            # Housekeeping must never invalidate a successfully published pointer.
            pass
        return result

    def _prune(self, workspace: Workspace, state: dict) -> None:
        directory = self._workspace_dir(workspace) / "checkpoints"
        protected = {state.get("checkpoint"), state.get("last_good"), *state.get("recovery_checkpoints", [])}
        paths = [path for path in directory.glob("*.json") if DIGEST.fullmatch(path.stem) and not path.is_symlink()]
        paths.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
        for path in paths[HISTORY_LIMIT:]:
            if path.stem not in protected:
                try:
                    path.unlink()
                except OSError:
                    # Pruning is housekeeping, not a condition of the durable publication.
                    pass

    def read_profile(self) -> dict:
        _private_directory(self.root, create=False)
        return _read_private(self.root / "profile.json")

    def write_profile(self, result: dict) -> None:
        _private_directory(self.root)
        atomic_json(self.root / "profile.json", result)

    def read_verified_profile(self) -> dict:
        _private_directory(self.root, create=False)
        return _read_private(self.root / "profile-last-verified.json")

    def write_verified_profile(self, result: dict) -> None:
        _private_directory(self.root)
        atomic_json(self.root / "profile-last-verified.json", result)

    def write_migration(self, manifest: dict) -> None:
        _private_directory(self.root)
        path = self.root / "migration.json"
        if path.exists() or path.is_symlink():
            if _read_private(path) != manifest:
                raise StateError("another migration manifest already exists; keep it for recovery")
            return
        atomic_json(path, manifest)
