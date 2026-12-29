"""Private files of the workspace lifecycle: configuration, chosen states, saves and their history.

A save is immutable and addressed by its content digest. The state of a
workspace names its current save. Every change of a state or of the list of
open workspaces reads and writes it under one short lock, because the final
save may run beside a procedure that is stopping.
"""
from __future__ import annotations

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import fcntl
import hashlib
import json
import os
import re
import stat
import tomllib
import uuid

from . import checkpoint, storage
from .login_status import _now, runtime_root
from .util import CommandError, atomic_json, data_home, environment_path

SCHEMA = 1
STATES = frozenset({"active", "background", "parked"})
ID = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z")
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
HISTORY_LIMIT = 8  # The newest saves, and as many that the last openings started from.


class StateError(CommandError):
    """A configuration or a record that cannot be used."""


@dataclass(frozen=True)
class Workspace:
    id: str
    name: str
    background_cpu_weight: int = 20
    active_cpu_weight: int = 100
    background_io_weight: int | None = None
    active_io_weight: int | None = None
    external_app_ids: tuple[str, ...] = ()
    external_stop_argv: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def cpu_weight(self, state: str) -> int:
        return self.background_cpu_weight if state == "background" else self.active_cpu_weight

    def io_weight(self, state: str) -> int | None:
        return self.background_io_weight if state == "background" else self.active_io_weight


@dataclass(frozen=True)
class Application:
    id: str
    workspace: str
    argv: tuple[str, ...]
    stateless: bool = False


@dataclass(frozen=True)
class Configuration:
    workspaces: dict[str, Workspace]
    profiles: dict[str, dict[str, str]]
    applications: dict[str, Application]
    enabled: bool = False
    compact_workspaces: bool = False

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
        if (type(stateless) is not bool or row.get("restart_on_failure", False) is not False
                or row.get("headless") is not True):
            raise StateError(f"application {identifier} has an invalid stop/restart policy")
        applications[identifier] = Application(identifier, row["workspace"], tuple(argv), stateless)
    return Configuration(workspaces, profiles, applications, document.get("enabled", False), compact)


def configured() -> bool:
    """Whether lifecycle mode is enabled. A malformed existing config must fail closed."""
    path = config_path()
    if not path.exists() and not path.is_symlink():
        # A removed configuration must not look like a fresh installation while saves exist.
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


def initial_state(workspace: Workspace, *, desired: str = "parked") -> dict:
    return {"version": SCHEMA, "id": workspace.id, "name": workspace.name, "revision": 0, "desired": desired,
            "checkpoint": None, "saved_at": None, "openings": [], "recovery_checkpoints": [], "services": [],
            "retained_conversations": {}}


# The previous release refuses a state without these, and a rollback starts it on the same files.
def _previous_release(state: dict) -> dict:
    return {"observed": "parked" if state["desired"] == "parked" else "unknown", "phase": "idle",
            "last_good": None, "transition": None, "receipts": {}, "runtime": {}, "attention": []}


def _digests(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and DIGEST.fullmatch(item) for item in value)


def _state(workspace: Workspace, document: dict) -> dict:
    """The fields of a stored state that count; one of the previous release has some more."""
    state = initial_state(workspace)
    state.update({key: document[key] for key in state if key in document}, name=workspace.name)
    state["services"] = document.get("services", sorted(document.get("runtime") or {}))
    if (state["version"] != SCHEMA or state["id"] != workspace.id or type(state["revision"]) is not int
            or state["desired"] not in STATES or not _digests([state["checkpoint"]] if state["checkpoint"] else [])
            or not _digests(state["openings"]) or not _digests(state["recovery_checkpoints"])
            or not isinstance(state["services"], list) or not isinstance(state["retained_conversations"], dict)):
        raise StateError(f"the state of {workspace.name} is damaged")
    return state


def _retain_conversations(retained: dict, snapshot: dict) -> None:
    """Remember the agent conversations of a save for a manual resume; a later save may hold an empty shell."""
    from .conversations import identity, record
    for session in snapshot.get("sessions", []):
        for window in session.get("windows", []):
            for pane in window.get("panes", []):
                if (found := identity(pane)) is not None:
                    retained[f"{found[0]}:{found[1]}"] = {
                        "conversation": record(pane), "session": session["name"], "window": window["index"],
                        "pane": pane["index"], "cwd": pane["cwd"]}


@dataclass(frozen=True)
class OpenWorkspace:
    """One workspace of this session. A save covers it only when its opening has ended."""
    state: str  # active, background or opening
    windows: dict[int, int]  # GNOME's window number -> position of its record in the current save


class Store:
    def __init__(self, root: Path | None = None):
        self.root = root if root is not None else data_home() / "lifecycle"

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Held only while files are read and written, never while anything is waited for."""
        _private_directory(self.root)
        descriptor = os.open(self.root / "state.lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def _directory(self, workspace: Workspace) -> Path:
        return self.root / _identifier(workspace.id)

    def _state_path(self, workspace: Workspace) -> Path:
        return self._directory(workspace) / "state.json"

    def exists(self, workspace: Workspace) -> bool:
        return os.path.lexists(self._state_path(workspace))

    def read(self, workspace: Workspace) -> dict:
        """The stored state. A workspace that was never opened is parked and has no save."""
        try:
            return _state(workspace, _read_private(self._state_path(workspace)))
        except FileNotFoundError:
            return initial_state(workspace)

    def _write(self, workspace: Workspace, state: dict) -> dict:
        _private_directory(self._directory(workspace))
        state = {**state, "revision": state["revision"] + 1}
        atomic_json(self._state_path(workspace), {**_previous_release(state), **state, "updated_at": _now()})
        return state

    def choose(self, targets: dict[Workspace, str], profile: str | None) -> None:
        """Record what the user chose last; from now on every procedure works towards it."""
        with self.lock():
            for workspace, desired in targets.items():
                try:
                    self._write(workspace, {**self.read(workspace), "desired": desired})
                except StateError:
                    pass  # The procedure shows its damaged state; the other choices count.
            atomic_json(self.root / "profile.json", {
                "version": SCHEMA, "id": profile, "token": uuid.uuid4().hex, "outcomes": {},
                "targets": {workspace.id: desired for workspace, desired in targets.items()}})

    def profile(self) -> str | None:
        try:
            return _read_private(self.root / "profile.json").get("id")
        except (FileNotFoundError, StateError):
            return None

    # Saves

    def _save_path(self, workspace: Workspace, digest: str) -> Path:
        return self._directory(workspace) / "checkpoints" / f"{digest}.json"

    def recipe(self, workspace: Workspace, digest: str) -> dict:
        """The snapshot of one save."""
        if not DIGEST.fullmatch(digest):
            raise StateError("name a save by its digest from `wsctl lifecycle history`")
        try:
            document = _read_private(self._save_path(workspace, digest))
        except FileNotFoundError as error:
            raise StateError(f"a save of {workspace.name} is missing") from error
        snapshot = document.get("snapshot")
        if (document.get("version") != SCHEMA or document.get("id") != workspace.id
                or not isinstance(snapshot, dict) or recipe_digest(snapshot) != digest):
            raise StateError(f"a save of {workspace.name} is damaged")
        snapshot = checkpoint.migrate(snapshot)
        storage.validate(snapshot)
        return snapshot

    def _publish(self, workspace: Workspace, state: dict, snapshot: dict) -> dict:
        snapshot = checkpoint.migrate(snapshot)
        storage.validate(snapshot)
        digest = recipe_digest(snapshot)
        _retain_conversations(state["retained_conversations"], snapshot)
        if self._unchanged(workspace, state["checkpoint"], snapshot):
            return self._write(workspace, state)
        path = self._save_path(workspace, digest)
        _private_directory(path.parent)
        atomic_json(path, {"version": SCHEMA, "id": workspace.id, "digest": digest, "snapshot": snapshot})
        state = self._write(workspace, {**state, "checkpoint": digest})
        self._prune(workspace, state)
        return state

    def _unchanged(self, workspace: Workspace, digest: str | None, snapshot: dict) -> bool:
        """A new time alone makes no new save."""
        try:
            return digest is not None and {**self.recipe(workspace, digest), "created_at": None} == {
                **snapshot, "created_at": None}
        except (OSError, ValueError, RuntimeError):
            return False

    def _saves(self, workspace: Workspace) -> list[Path]:
        """Every kept save, the newest first."""
        paths = [path for path in (self._directory(workspace) / "checkpoints").glob("*.json")
                 if DIGEST.fullmatch(path.stem) and not path.is_symlink()]
        return sorted(paths, key=lambda path: path.stat().st_mtime_ns, reverse=True)

    def _prune(self, workspace: Workspace, state: dict) -> None:
        kept = {state["checkpoint"], *state["openings"], *state["recovery_checkpoints"]}
        for path in self._saves(workspace)[HISTORY_LIMIT:]:
            if path.stem not in kept:
                path.unlink(missing_ok=True)

    def history(self, workspace: Workspace) -> list[dict]:
        try:
            state = self.read(workspace)
        except StateError:
            state = initial_state(workspace)  # A damaged state must not hide the saves.
        rows = []
        for path in self._saves(workspace):
            row = {"digest": path.stem, "current": path.stem == state["checkpoint"],
                   "opened_from": path.stem in state["openings"], "pinned": path.stem in state["recovery_checkpoints"]}
            try:
                row.update(valid=True, created_at=self.recipe(workspace, path.stem).get("created_at"))
            except (OSError, ValueError, RuntimeError):
                row["valid"] = False
            rows.append(row)
        return rows

    def select(self, workspace: Workspace, digest: str) -> None:
        """Make an older save the current one. A damaged state is put aside."""
        self.recipe(workspace, digest)
        with self.lock():
            try:
                state = self.read(workspace)
            except StateError:
                path = self._state_path(workspace)
                path.rename(path.with_name(f"damaged-{uuid.uuid4().hex[:12]}.json"))
                state = initial_state(workspace)
            self._write(workspace, {**state, "checkpoint": digest})

    def start_opening(self, workspace: Workspace) -> dict:
        """Remember the save an opening starts from, so that the history keeps it."""
        with self.lock():
            state = self.read(workspace)
            if (digest := state["checkpoint"]) is None:
                return state
            openings = [digest, *(item for item in state["openings"] if item != digest)][:HISTORY_LIMIT]
            return self._write(workspace, {**state, "openings": openings})

    def add_service(self, workspace: Workspace, application: str) -> None:
        with self.lock():
            state = self.read(workspace)
            self._write(workspace, {**state, "services": sorted({*state["services"], application})})

    def save_migration(self, manifest: dict, entries: dict[Workspace, dict]) -> None:
        with self.lock():
            path = self.root / "migration.json"
            if os.path.lexists(path) and _read_private(path) != manifest:
                raise StateError("another migration manifest already exists; keep it for recovery")
            atomic_json(path, manifest)
            for workspace, entry in entries.items():
                state = initial_state(workspace, desired=entry["desired"])
                if entry.get("snapshot") is None:
                    self._write(workspace, state)
                else:
                    self._publish(workspace, state, entry["snapshot"])

    # The workspaces that are open in this session

    def opened(self) -> dict[str, OpenWorkspace]:
        try:
            document = _read_private(runtime_root() / "open-workspaces.json")
            if document["session"] not in {None, (session := session_id())} and session is not None:
                return {}
            return {identifier: OpenWorkspace(item["state"], {int(key): value for key, value in item["windows"].items()})
                    for identifier, item in document["workspaces"].items()}
        except FileNotFoundError:
            return {}
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise StateError("the list of open workspaces is damaged") from error

    def _write_opened(self, opened: dict[str, OpenWorkspace]) -> None:
        atomic_json(runtime_root() / "open-workspaces.json", {
            "version": 1, "session": session_id(),
            "workspaces": {identifier: {"state": item.state, "windows": item.windows}
                           for identifier, item in opened.items()}})

    def clear_opened(self) -> None:
        with self.lock():
            self._write_opened({})

    def join(self, workspace: Workspace, state: str, windows: dict[int, int] | None = None) -> None:
        """The opening of a workspace has ended, or an open one changes between Active and Background."""
        with self.lock():
            opened = self.opened()
            windows = opened[workspace.id].windows if windows is None else windows
            self._write_opened({**opened, workspace.id: OpenWorkspace(state, windows)})

    def leave(self, identifiers: Collection[str]) -> None:
        with self.lock():
            self._write_opened({key: item for key, item in self.opened().items() if key not in identifiers})

    def save(self, workspaces: dict[Workspace, tuple[dict, dict[int, int], list[str]]]) -> dict[str, str]:
        """Write all workspaces of one save, each as (snapshot, windows, services).

        One that was parked or takes an older save meanwhile keeps what it has.

        Return why a workspace could not be saved; the others are saved all the same.
        """
        errors = {}
        with self.lock():
            opened = self.opened()
            for workspace, (snapshot, windows, services) in workspaces.items():
                if workspace.id not in opened or opened[workspace.id].state == "opening":
                    continue
                try:
                    state = {**self.read(workspace), "services": services, "saved_at": snapshot["created_at"]}
                    self._publish(workspace, state, snapshot)
                    opened[workspace.id] = OpenWorkspace(opened[workspace.id].state, windows)
                except (OSError, RuntimeError, ValueError) as error:
                    errors[workspace.id] = str(error)
            self._write_opened(opened)
        return errors

    def last_save(self) -> dict | None:
        try:
            document = _read_private(self.root / "last-save.json")
            return {key: document[key] for key in ("at", "notes", "error")}
        except (FileNotFoundError, StateError, KeyError):
            return None

    def write_last_save(self, notes: list[str], error: str | None = None) -> None:
        _private_directory(self.root)
        atomic_json(self.root / "last-save.json", {"version": 1, "at": _now(), "notes": notes, "error": error})


def session_id() -> str | None:
    """The GNOME session, as the HUD names it: a hash of the session manager's unique bus name."""
    from . import gnome_session as session
    try:
        bus = session.Gio.bus_get_sync(session.Gio.BusType.SESSION, None)
        owner = bus.call_sync(
            session.DBUS_BUS_NAME, session.DBUS_OBJECT, session.DBUS_INTERFACE, "GetNameOwner",
            session.GLib.Variant("(s)", (session.SESSION_BUS_NAME,)),
            session.GLib.VariantType.new("(s)"), session.Gio.DBusCallFlags.NONE, 2000, None,
        ).unpack()[0]
    except (AttributeError, session.GLib.Error):
        return None
    return hashlib.sha256(str(owner).encode()).hexdigest()[:16]


def saved_sessions() -> set[str]:
    """The tmux sessions of the current saves; a new terminal must not take such a name."""
    store, names = Store(), set()
    if configured():
        for workspace in load_config().workspaces.values():
            if digest := store.read(workspace)["checkpoint"]:
                names |= {session["name"] for session in store.recipe(workspace, digest)["sessions"]}
    return names
