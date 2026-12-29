"""The user's request to stop the restore after login, as the HUD writes it."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat

from . import operations


def _private_startup_json(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("unsafe startup cancellation record")
        data = stream.read(8193)
    if len(data) > 8192:
        raise ValueError("oversized startup cancellation record")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("startup cancellation record is not an object")
    return value


def _abort_matches(receipt: dict, context: operations.OperationContext) -> bool:
    return (receipt.get("schema_version") == 1 and receipt.get("mode") == "startup"
            and receipt.get("session_id") == context.login_generation
            and receipt.get("operation_id") == context.operation_id
            and receipt.get("operation_context") == context.to_dict())


def abort_requested(context: operations.OperationContext) -> bool:
    if context.mode != "startup" or context.boot_id != operations.boot_id():
        return False
    from .login_status import runtime_root
    try:
        return _abort_matches(_private_startup_json(runtime_root() / "startup-abort.json"), context)
    except (OSError, ValueError, TypeError):
        return False
