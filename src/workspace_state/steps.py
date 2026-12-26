"""The steps of a one-way procedure: open a window, find it, move it once.

Every step is done once. A step that surely did not happen raises NotDone with
one sentence for the user, and the procedure goes on. Only Critical stops it.
"""
from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import AbstractContextManager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass
import queue
import threading
import time
from typing import Any, TypeVar

from . import desktop
from .concurrency import completed_jobs
from .provider_results import (EvidenceState, PhaseEvidence, ProviderCount, ProviderItemResult,
                               ProviderRestoreError)
from .util import CommandError

T = TypeVar("T")
COMPANION_SECONDS = 60  # An answer from Chrome, the editor or the file manager.
WINDOW_SECONDS = 60  # The app has shown the window that is to be moved.
CLOSE_SECONDS = 10
READ_SECONDS = 8  # The list of one app's windows, for a save.
POLL_SECONDS = .2
ANNOUNCE_SECONDS = 200  # Above the limit of a procedure; the announcement of one that died ends by itself.


class NotDone(CommandError):
    """A step surely did not happen; the text is one short sentence for the user."""


class Unavailable(CommandError):
    """An app did not answer a save, so its windows come from the previous save."""


class Critical(CommandError):
    """The system itself does not respond; the procedure ends."""


class Stopped(CommandError):
    """The session is ending or the user stopped the restore: no new step begins."""


class Desktop:
    """GNOME's window list for one procedure: one reader, many waiting steps.

    `others` names the open workspaces that the procedure does not touch. A
    window there belongs to them and is never taken for a saved one.
    """

    def __init__(self, *, others: Collection[str] = (), stop: Callable[[], str | None] = lambda: None):
        self.others = frozenset(others)
        self._stop = stop
        self._lock = threading.Lock()
        self._read_at = float("-inf")
        self._shell: dict[str, Any] = {}
        self._claims: set[int] = set()
        self._turns: dict[object, threading.RLock] = {}
        self._outcomes: dict[object, tuple[Any, Exception | None]] = {}

    def check(self) -> None:
        """Every step begins here."""
        if reason := self._stop():
            raise Stopped(reason)

    def shell(self) -> dict[str, Any]:
        """The window list, read at most POLL_SECONDS ago."""
        with self._lock:
            if time.monotonic() - self._read_at >= POLL_SECONDS:
                self._shell = desktop.capture_shell()
                self._read_at = time.monotonic()
                if not self._shell.get("available"):
                    raise Critical("GNOME Shell does not respond")
            return self._shell

    def windows(self) -> list[dict[str, Any]]:
        """Windows that a saved one may be: not taken yet and not on another open workspace."""
        shell = self.shell()
        names = {item["index"]: item.get("name") for item in shell.get("workspaces", [])}
        with self._lock:
            return [window for window in shell["windows"]
                    if window["id"] not in self._claims and names.get(window["workspace"]) not in self.others]

    def claim(self, window_id: int) -> bool:
        """Take a window for one saved window; the first caller gets it."""
        with self._lock:
            if window_id in self._claims:
                return False
            self._claims.add(window_id)
            return True

    def take(self, matches: Callable[[dict[str, Any]], bool]) -> int | None:
        """Claim the first free window that matches; windows that look the same go in order."""
        return next((window["id"] for window in sorted(self.windows(), key=lambda item: item["id"])
                     if matches(window) and self.claim(window["id"])), None)

    def elsewhere(self, matches: Callable[[dict[str, Any]], bool]) -> str | None:
        """The other open workspace that already shows such a window."""
        shell = self.shell()
        names = {item["index"]: item.get("name") for item in shell.get("workspaces", [])}
        return next((names[window["workspace"]] for window in shell["windows"]
                     if names.get(window["workspace"]) in self.others and matches(window)), None)

    def turn(self, key: object) -> AbstractContextManager:
        """Steps with the same key go one after another."""
        with self._lock:
            return self._turns.setdefault(key, threading.RLock())

    def once(self, key: object, step: Callable[[], T]) -> T:
        """Do a step that several windows share, such as starting their app; all get its outcome."""
        with self.turn(key):
            if key not in self._outcomes:
                self.check()
                try:
                    self._outcomes[key] = (step(), None)
                except Exception as error:
                    self._outcomes[key] = (None, error)
            result, error = self._outcomes[key]
        if error is not None:
            raise error
        return result

    def wait(self, step: Callable[[], T | None], seconds: float) -> T | None:
        """Repeat a question until it has an answer, the limit has passed or the procedure stops."""
        deadline = time.monotonic() + seconds
        while True:
            self.check()
            if (answer := step()) is not None:
                return answer
            if time.monotonic() >= deadline:
                return None
            time.sleep(POLL_SECONDS)

    def wait_window(self, find: Callable[[], int | None], label: str) -> int:
        """Wait until the app shows the window that a step has just opened."""
        window_id = self.wait(find, WINDOW_SECONDS)
        if window_id is None:
            raise NotDone(f"{label} did not open")
        return window_id


def side_by_side(jobs: dict[Any, Callable[[], T]], check: Callable[[], None],
                 seconds: float = float("inf")) -> Iterator[tuple[Any, T | None, Exception | None]]:
    """Run jobs at the same time and yield each as it ends, for at most `seconds`.

    `check` may raise to leave at once. A job that never ends holds nobody up,
    because its thread does not outlive the program.
    """
    ended: queue.SimpleQueue = queue.SimpleQueue()

    def run(key: Any, job: Callable[[], T]) -> None:
        try:
            ended.put((key, job(), None))
        except Exception as error:
            ended.put((key, None, error))

    for key, job in jobs.items():
        threading.Thread(target=copy_context().run, args=(run, key, job), daemon=True).start()
    deadline = time.monotonic() + seconds
    left = len(jobs)
    while left and time.monotonic() < deadline:
        try:
            answer = ended.get(timeout=POLL_SECONDS)
        except queue.Empty:
            check()  # Only now: what has already ended still counts.
            continue
        left -= 1
        yield answer


def move(window_id: int, placement: dict[str, Any], label: str, *, key: str | None = None) -> str | None:
    """Ask GNOME once for the saved place. Return a sentence if the monitor is missing."""
    try:
        answer = desktop.place(window_id, placement, key=key)
    except CommandError as error:
        raise Critical(f"the window mover does not respond: {error}") from error
    if answer["status"] == "failed":
        raise NotDone(f"{label} could not be moved: {answer.get('message') or 'its window is gone'}")
    if answer["status"] == "displaced":
        return f"{label} waits for monitor {desktop.monitor_label(placement)}"
    return None


@dataclass(frozen=True)
class Row:
    """One saved window. `open` finds the window or opens it once, and returns its GNOME number."""
    identifier: str
    label: str  # As the user knows the window: "Viber", "VS Code notes".
    app_ids: tuple[str, ...]  # What GNOME may call its app; announced to the window mover.
    placement: dict[str, Any] | None
    open: Callable[[Desktop], int]


def announced(rows: Iterable[Row], *, seconds: int = ANNOUNCE_SECONDS) -> AbstractContextManager:
    """Let the window mover give each of these windows its workspace before GNOME shows it."""
    windows = [{"key": row.identifier, "app_ids": list(row.app_ids), "workspace": row.placement["workspace_name"]}
               for row in rows if row.app_ids and (row.placement or {}).get("workspace_name")]
    return desktop.announced(windows, seconds=seconds) if windows else nullcontext()


def restore(row: Row, desk: Desktop, *, place: bool = True) -> tuple[int, str | None]:
    """Open one saved window and move it once; return its number and a sentence, if there is one."""
    desk.check()
    try:
        window_id = row.open(desk)
    except (NotDone, Critical, Stopped):
        raise
    except (CommandError, OSError, ValueError) as error:
        raise NotDone(f"{row.label} did not open: {error}") from error
    return window_id, (
        move(window_id, row.placement, row.label, key=row.identifier) if place and row.placement else None)


def restore_rows(provider: str, rows: Iterable[Row], *, dry_run: bool = False, place: bool = True,
                 reporter: Callable[[str, str, int, int], None] | None = None,
                 desk: Desktop | None = None) -> ProviderCount:
    """For the older commands, which restore one kind of app at a time and count its windows."""
    rows = list(rows)
    done = 0
    results, problems = [], []

    def report(state: str, message: str) -> None:
        print(message, flush=True)
        if reporter:
            reporter(state, message, done, len(rows))

    if dry_run:
        for row in rows:
            report("running", f"{row.label}: would be opened")
        return ProviderCount(len(rows))
    desk = desk or Desktop()
    jobs = {str(index): lambda row=row: restore(row, desk, place=place) for index, row in enumerate(rows)}
    with announced(rows) if place else nullcontext():
        for index, result, error in completed_jobs(jobs, workers=max(1, len(jobs)), nested=True):
            row = rows[int(index)]
            if error is not None and not isinstance(error, NotDone):
                raise error
            note = result[1] if result else str(error)
            if note:
                problems.append(note)
            done += error is None
            state = EvidenceState.VERIFIED if error is None else EvidenceState.FAILED
            results.append(ProviderItemResult(
                provider, row.identifier, PhaseEvidence(state, note or ""), PhaseEvidence(EvidenceState.SKIPPED),
                PhaseEvidence(state if place else EvidenceState.SKIPPED, note or "")))
            report("running", note or f"{row.label}: open")
    if done < len(rows):
        report("failed", "; ".join(problems))
        raise ProviderRestoreError("; ".join(problems), results)
    report("ready" if rows else "skipped", "; ".join(problems) or f"Restored {done} window(s)")
    return ProviderCount(done, results)
