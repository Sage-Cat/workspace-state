"""The identity of one restore after login, its end states, and the lock of the session client."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import math
import os
from pathlib import Path
import time
from typing import Iterator
from uuid import uuid4


def boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


@dataclass(frozen=True)
class OperationContext:
    boot_id: str
    login_generation: str
    operation_id: str
    mode: str
    attempt: int
    deadline: float

    @classmethod
    def create(cls, generation: str, mode: str, *, budget: float, operation_id: str | None = None,
               attempt: int = 1) -> OperationContext:
        return cls.from_dict(dict(boot_id=boot_id(), login_generation=generation,
                                  operation_id=operation_id or uuid4().hex, mode=mode,
                                  attempt=attempt, deadline=time.monotonic() + budget))

    @classmethod
    def from_dict(cls, value: object) -> OperationContext:
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise ValueError("incomplete operation context")
        if any(not isinstance(value[k], str) or not value[k] for k in
               ("boot_id", "login_generation", "operation_id")):
            raise ValueError("invalid operation identity")
        if value["mode"] != "startup":
            raise ValueError("invalid operation mode")
        if type(value["attempt"]) is not int or value["attempt"] < 1:
            raise ValueError("invalid operation attempt")
        deadline = value["deadline"]
        if isinstance(deadline, bool) or not isinstance(deadline, (float, int)) or \
                not math.isfinite(deadline) or deadline <= 0:
            raise ValueError("invalid operation deadline")
        return cls(**value)

    def to_dict(self) -> dict:
        return asdict(self)


@contextmanager
def coordinator_lock(path: Path) -> Iterator[None]:
    """One coordinator per runtime directory, released even after a crash.

    Never unlink the lock inode: waiters must all contend on the same object.
    The descriptor is not inherited by restored applications or workers.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("another workspace lifecycle coordinator is already running") from error
        yield
    finally:
        os.close(descriptor)


TRANSITIONS = {
    "running": {"completed", "failed", "cancelled"},
    "cancelled": set(), "completed": set(), "failed": set(),
}


def transition(document: dict, target: str) -> None:
    previous = document.get("operation_state", "running")
    if target != previous and target not in TRANSITIONS.get(previous, set()):
        raise ValueError(f"illegal operation transition {previous} -> {target}")
    document["operation_state"] = target
    # The status schema keeps both flags, but nothing is authorized or recovered.
    document["recovery_pending"] = False
    document["commit_authorized"] = False
