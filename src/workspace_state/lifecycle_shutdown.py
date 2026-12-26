"""GNOME session client that runs the final save of the workspace lifecycle.

The base client provides the one bounded process group of the save and the
GNOME and logind protocol, including a cancelled power-off.
"""
from __future__ import annotations

import argparse
import os
import signal
import socket
import sys

from . import gnome_session as session, lifecycle_store

Gio = session.Gio
GLib = session.GLib
APP_ID = "org.sagecat.WorkspaceState.LifecycleCheckpoint"


def _check_enabled() -> bool:
    """A read-only condition shared by the lifecycle user services."""
    if lifecycle_store.configured():
        return True
    print("wsctl: lifecycle mode is disabled", flush=True)
    return False


class LifecycleShutdownClient(session.GnomeSessionClient):
    def register(self) -> None:
        # The coordinator lock keeps this marker and the delay inhibitor to one client.
        session.clear_marker()
        self._acquire_delay_inhibitor()
        result = self.connection.call_sync(
            session.SESSION_BUS_NAME,
            session.SESSION_OBJECT,
            session.SESSION_INTERFACE,
            "RegisterClient",
            GLib.Variant("(ss)", (APP_ID, os.environ.get("DESKTOP_AUTOSTART_ID", ""))),
            GLib.VariantType.new("(o)"),
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        self.client_path = str(result.unpack()[0])
        self.subscription_id = self.connection.signal_subscribe(
            session.SESSION_BUS_NAME, session.CLIENT_INTERFACE, None,
            self.client_path, None, Gio.DBusSignalFlags.NONE, self._on_signal, None,
        )
        if self._system_connection is not None:
            self._prepare_subscription_id = self._system_connection.signal_subscribe(
                session.LOGIN1_BUS_NAME, session.LOGIN1_MANAGER_INTERFACE, "PrepareForShutdown",
                session.LOGIN1_OBJECT, None, Gio.DBusSignalFlags.NONE, self._on_prepare_for_shutdown, None,
            )
        print("wsctl: lifecycle final checkpoint is armed", flush=True)

    def _final_save_command(self) -> list[str]:
        return [str(self.bin_dir / "wsctl"), "lifecycle", "checkpoint", "--auto", "--final"]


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
    client = LifecycleShutdownClient(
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
        # No GNOME or system-bus side effects before taking the same lock used
        # by the legacy GNOME session client and the former save-only client.
        with session.operations.coordinator_lock(session.status_path().parent / "coordinator.lock"):
            if not _check_enabled():
                return 0
            return _run_client()
    except (GLib.Error, ImportError, OSError, RuntimeError, ValueError) as error:
        print(f"wsctl: lifecycle shutdown service refused: {error}", file=sys.stderr, flush=True)
        return 1 if args.check else 2


if __name__ == "__main__":
    raise SystemExit(main())
