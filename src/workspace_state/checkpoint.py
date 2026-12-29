"""The version of a snapshot, and how an older one is read."""
from __future__ import annotations

from copy import deepcopy

# Version 8 introduces the explicit VSCodium product identity. Older writers
# must not read such a recipe as VS Code or drop the product distinction.
CURRENT_VERSION = 8


def newer_version(snapshot: object) -> int | None:
    """Return a schema version this code is too old to understand, if any."""
    version = snapshot.get("version") if isinstance(snapshot, dict) else None
    return version if type(version) is int and version > CURRENT_VERSION else None


def migrate(snapshot: dict) -> dict:
    if not isinstance(snapshot, dict):
        raise ValueError("workspace checkpoint must be an object")
    version = snapshot.get("version", 1)
    if newer_version(snapshot) is not None:
        raise ValueError(f"workspace checkpoint version {version} is newer than this wsctl "
                         f"supports ({CURRENT_VERSION}); install the newer release")
    if type(version) is not int or version not in range(1, CURRENT_VERSION + 1):
        raise ValueError(f"unsupported workspace checkpoint version: {version!r}")
    value = deepcopy(snapshot)
    if version == 1:
        # Legacy Chrome and terminal placement remain readable by providers.
        # Retain original fields while making the top-level contract explicit.
        value["version"] = 2
        version = 2
    if version == 2:
        value["version"] = 3
        version = 3
    if version == 3:
        value["version"] = 4
        if "chrome" in value and "browsers" not in value:
            value["browsers"] = {"google_chrome": deepcopy(value["chrome"])}
        version = 4
    if version == 4:
        value["version"] = 5
        value.setdefault("capture_context", None)  # Legacy evidence is unknown.
        version = 5
    if version in (5, 6, 7):
        value["version"] = CURRENT_VERSION
    return value
