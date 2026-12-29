"""The service that keeps the session client of the final save while a login lasts."""
from __future__ import annotations

import argparse
import os
import signal
import socket
import sys

from . import gnome_session as session, lifecycle_store, operations
from .login_status import runtime_root

Gio = session.Gio
GLib = session.GLib


def _check_enabled() -> bool:
    """A read-only condition shared by the lifecycle user services."""
    try:
        if lifecycle_store.configured():
            return True
    except lifecycle_store.StateError as error:  # The services run, so that wsctl shows this as its red result.
        print(f"wsctl: {error}", file=sys.stderr, flush=True)
        return True
    print("wsctl: lifecycle mode is disabled", flush=True)
    return False


def _notify_ready() -> None:
    # Popped: the final checkpoint child must not inherit the service socket.
    address = os.environ.pop("NOTIFY_SOCKET", None)
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
        notifier.sendto(b"READY=1", address)


def _run_client() -> int:
    loop = GLib.MainLoop()
    connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    system_connection = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
    client = session.GnomeSessionClient(
        connection, loop, session._bin_dir(),
        delay_inhibitor=session.DelayInhibitor(system_connection),
        system_connection=system_connection,
    )
    try:
        client.register()
        # The restore starts after this unit: the marker of the last session is
        # gone by then, and a power-off during the restore is noticed.
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, client.stop)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, client.stop)
        _notify_ready()
        loop.run()
    finally:
        client.unregister()
    return client.exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="only tell whether lifecycle mode is enabled")
    args = parser.parse_args(argv)
    try:
        if not _check_enabled():
            return 1 if args.check else 0
        if args.check:
            return 0
        # No GNOME or system-bus side effects before taking the lock that the
        # coordinator of an older release holds as well.
        with operations.coordinator_lock(runtime_root() / "coordinator.lock"):
            if not _check_enabled():
                return 0
            return _run_client()
    except (GLib.Error, ImportError, OSError, RuntimeError, ValueError) as error:
        print(f"wsctl: lifecycle shutdown service refused: {error}", file=sys.stderr, flush=True)
        return 1 if args.check else 2


if __name__ == "__main__":
    raise SystemExit(main())
