"""Private, independently recoverable workspace lifecycle records.

A checkpoint is immutable and addressed by its content digest. Only the small
state record is replaced on a transition; a corrupt state never authorizes a
restore from an older checkpoint. Callers hold the desktop operation lock for
all writes, and revisions detect accidental stale writes.
"""
from __future__ import annotations

from dataclasses import dataclass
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


@dataclass(frozen=True)
class Application:
    id: str
    workspace: str
    argv: tuple[str, ...]
    stateless: bool = False
    restart_on_failure: bool = False


@dataclass(frozen=True)
class Configuration:
    workspaces: dict[str, Workspace]
    profiles: dict[str, dict[str, str]]
    applications: dict[str, Application]
    enabled: bool = False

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


def load_config(path: Path | None = None) -> Configuration:
    path = path or config_path()
    try:
        with path.open("rb") as stream:
            document = tomllib.load(stream)
    except (OSError, ValueError) as error:
        raise StateError(f"cannot read lifecycle configuration: {error}") from error
    if document.get("version") != SCHEMA or type(document.get("enabled", False)) is not bool:
        raise StateError("unsupported lifecycle configuration version or enabled flag")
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
        workspaces[identifier] = Workspace(
            identifier, name, _weight(row.get("background_cpu_weight", 20)),
            _weight(row.get("active_cpu_weight", 100)),
            _weight(row.get("background_io_weight"), optional=True),
            _weight(row.get("active_io_weight"), optional=True),
            tuple(safe_apps),
        )
    profiles = document.get("profiles", {})
    if not isinstance(profiles, dict):
        raise StateError("invalid lifecycle profiles")
    for identifier, mapping in profiles.items():
        _identifier(identifier)
        if (not isinstance(mapping, dict) or set(mapping) != set(workspaces)
                or any(not isinstance(value, str) or value not in STATES for value in mapping.values())):
            raise StateError(f"profile {identifier} must specify a valid state for every workspace ID")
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
        if type(stateless) is not bool or type(restart) is not bool or (restart and not stateless):
            raise StateError(f"application {identifier} has an invalid stop/restart policy")
        applications[identifier] = Application(identifier, row["workspace"], tuple(argv), stateless, restart)
    return Configuration(workspaces, profiles, applications, document.get("enabled", False))


def configured() -> bool:
    """A malformed existing config must fail closed, even for legacy commands."""
    path = config_path()
    if not path.exists() and not path.is_symlink():
        return False
    return load_config(path).enabled


def _private_directory(path: Path) -> None:
    if not path.exists():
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
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_size > 32 * 1024 * 1024):
                raise StateError(f"lifecycle state file is not private: {path.name}")
            value = json.load(stream)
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
    transition = state.get("transition")
    if transition is not None and (not isinstance(transition, dict) or not isinstance(transition.get("token"), str)
                                   or not transition["token"]):
        raise StateError(f"invalid transition journal for {workspace.id}")
    if state["phase"] != "idle" and transition is None:
        raise StateError(f"missing transition journal for {workspace.id}")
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
        rows = []
        for path in sorted(directory.glob("*.json")):
            if not DIGEST.fullmatch(path.stem):
                continue
            state = initial_state(workspace)
            state["checkpoint"] = path.stem
            try:
                snapshot = self.recipe(workspace, state)
                rows.append({"digest": path.stem, "valid": True, "created_at": snapshot.get("created_at")})
            except (OSError, ValueError, RuntimeError):
                rows.append({"digest": path.stem, "valid": False})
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
                state["attention"] = ["Damaged intent was retained; explicitly review the parked workspace before activation"]
                atomic_json(path, state)
                return state
            if current["phase"] != "idle" or current["runtime"]:
                raise StateError("an unfinished operation or owned runtime must be resolved before checkpoint recovery")
            # Preserve the existing intent and previous reference for inspection.
            state["revision"] = current["revision"]
            state["last_good"] = current.get("checkpoint")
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
        if old is not None:
            # Never turn an unreadable checkpoint into an implicitly accepted loss.
            self.recipe(workspace, state)
        if old == digest:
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
        self._prune(workspace, result)
        return result

    def _prune(self, workspace: Workspace, state: dict) -> None:
        directory = self._workspace_dir(workspace) / "checkpoints"
        protected = {state.get("checkpoint"), state.get("last_good")}
        paths = [path for path in directory.glob("*.json") if DIGEST.fullmatch(path.stem) and not path.is_symlink()]
        paths.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
        for path in paths[HISTORY_LIMIT:]:
            if path.stem not in protected:
                try:
                    path.unlink()
                except OSError:
                    # Pruning is housekeeping, not a condition of the durable publication.
                    pass

    def write_profile(self, result: dict) -> None:
        _private_directory(self.root)
        atomic_json(self.root / "profile.json", result)

    def write_migration(self, manifest: dict) -> None:
        _private_directory(self.root)
        path = self.root / "migration.json"
        if path.exists() or path.is_symlink():
            if _read_private(path) != manifest:
                raise StateError("another migration manifest already exists; keep it for recovery")
            return
        atomic_json(path, manifest)
