"""The GNOME session client that runs one bounded final save at shutdown."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

from .session_ending import clear_marker, write_marker

SESSION_BUS_NAME = "org.gnome.SessionManager"
SESSION_OBJECT = "/org/gnome/SessionManager"
SESSION_INTERFACE = "org.gnome.SessionManager"
CLIENT_INTERFACE = "org.gnome.SessionManager.ClientPrivate"
APP_ID = "org.sagecat.WorkspaceState.LifecycleCheckpoint"
DBUS_BUS_NAME = "org.freedesktop.DBus"
DBUS_OBJECT = "/org/freedesktop/DBus"
DBUS_INTERFACE = "org.freedesktop.DBus"
LOGIN1_BUS_NAME = "org.freedesktop.login1"
LOGIN1_OBJECT = "/org/freedesktop/login1"
LOGIN1_MANAGER_INTERFACE = "org.freedesktop.login1.Manager"
LOGIN1_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
DEFAULT_INHIBIT_DELAY_SECONDS = 5.0
FINAL_SAVE_BUDGET_CAP_SECONDS = 20.0
FINAL_SAVE_BUDGET_RESERVE_SECONDS = 3.0
FINAL_SAVE_KILL_GRACE_SECONDS = 1.0


def final_save_budget(inhibit_delay_max_seconds: float) -> float:
    """Return the final save budget inside logind's delay window."""
    return max(
        1.0,
        min(
            FINAL_SAVE_BUDGET_CAP_SECONDS,
            inhibit_delay_max_seconds - FINAL_SAVE_BUDGET_RESERVE_SECONDS,
        ),
    )


class DelayInhibitor:
    """Hold a logind delay lock so a power-off waits for the final save."""

    def __init__(self, connection: Gio.DBusConnection) -> None:
        self.connection = connection
        self._fd: int | None = None

    @property
    def active(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        reply, descriptors = self.connection.call_with_unix_fd_list_sync(
            LOGIN1_BUS_NAME,
            LOGIN1_OBJECT,
            LOGIN1_MANAGER_INTERFACE,
            "Inhibit",
            GLib.Variant(
                "(ssss)",
                (
                    "shutdown",
                    "workspace-state",
                    "Saving the workspace before power-off",
                    "delay",
                ),
            ),
            GLib.VariantType.new("(h)"),
            Gio.DBusCallFlags.NONE,
            5000,
            None,
            None,
        )
        handle = int(reply.unpack()[0])
        if descriptors is None:
            raise RuntimeError("logind returned no shutdown inhibitor descriptor list")
        descriptor = descriptors.get(handle)
        if descriptor < 0:
            raise RuntimeError("logind returned an invalid shutdown inhibitor descriptor")
        self._fd = descriptor

    def release(self) -> None:
        descriptor, self._fd = self._fd, None
        if descriptor is not None:
            os.close(descriptor)


class GnomeSessionClient:
    """One client per login: it answers GNOME and logind, and saves once when the session ends."""

    def __init__(
        self,
        connection: Gio.DBusConnection,
        loop: GLib.MainLoop,
        bin_dir: Path,
        delay_inhibitor: DelayInhibitor | None = None,
        system_connection: Gio.DBusConnection | None = None,
    ) -> None:
        self.connection = connection
        self.loop = loop
        self.bin_dir = bin_dir
        self._delay_inhibitor = delay_inhibitor
        self._system_connection = system_connection
        self.client_path: str | None = None
        self.subscription_id: int | None = None
        self._prepare_subscription_id: int | None = None
        # Final save state for the current shutdown attempt.
        self._final_started = False
        self._final_process: subprocess.Popen[bytes] | None = None
        self._final_started_at = 0.0
        self._final_deadline_source: int | None = None
        self._final_kill_source: int | None = None
        self._final_timed_out = False
        self._end_session_pending = False
        self._rearm_after_final = False
        self._quit_after_final = False
        self.exit_code = 0

    def register(self) -> None:
        # The coordinator lock keeps this marker and the delay inhibitor to one client.
        clear_marker()
        self._acquire_delay_inhibitor()
        result = self.connection.call_sync(
            SESSION_BUS_NAME,
            SESSION_OBJECT,
            SESSION_INTERFACE,
            "RegisterClient",
            GLib.Variant("(ss)", (APP_ID, os.environ.get("DESKTOP_AUTOSTART_ID", ""))),
            GLib.VariantType.new("(o)"),
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        self.client_path = str(result.unpack()[0])
        self.subscription_id = self.connection.signal_subscribe(
            SESSION_BUS_NAME, CLIENT_INTERFACE, None,
            self.client_path, None, Gio.DBusSignalFlags.NONE, self._on_signal, None,
        )
        if self._system_connection is not None:
            self._prepare_subscription_id = self._system_connection.signal_subscribe(
                LOGIN1_BUS_NAME, LOGIN1_MANAGER_INTERFACE, "PrepareForShutdown",
                LOGIN1_OBJECT, None, Gio.DBusSignalFlags.NONE, self._on_prepare_for_shutdown, None,
            )
        print("wsctl: lifecycle final checkpoint is armed", flush=True)

    def _acquire_delay_inhibitor(self) -> None:
        if self._delay_inhibitor is None:
            return
        try:
            self._delay_inhibitor.acquire()
        except (GLib.Error, OSError, RuntimeError) as error:
            # Without the lock the periodic checkpoint remains the floor.
            print(f"wsctl: could not take the logind delay lock: {error}",
                  file=sys.stderr, flush=True)

    def _release_delay_inhibitor(self, *, announce: bool = False) -> None:
        inhibitor = self._delay_inhibitor
        if inhibitor is None:
            return
        was_active = inhibitor.active
        inhibitor.release()
        if announce and was_active:
            print("wsctl: logind delay lock released", flush=True)

    def unregister(self) -> None:
        self._release_delay_inhibitor()
        if self._prepare_subscription_id is not None and self._system_connection is not None:
            self._system_connection.signal_unsubscribe(self._prepare_subscription_id)
            self._prepare_subscription_id = None
        if self.subscription_id is not None:
            self.connection.signal_unsubscribe(self.subscription_id)
            self.subscription_id = None
        if self.client_path is None:
            return
        try:
            self.connection.call_sync(
                SESSION_BUS_NAME,
                SESSION_OBJECT,
                SESSION_INTERFACE,
                "UnregisterClient",
                GLib.Variant("(o)", (self.client_path,)),
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
        except GLib.Error:
            # The session manager may already have left the bus during logout.
            pass
        self.client_path = None

    def _respond(self, success: bool, reason: str = "") -> None:
        if self.client_path is None:
            return
        try:
            self.connection.call_sync(
                SESSION_BUS_NAME,
                self.client_path,
                CLIENT_INTERFACE,
                "EndSessionResponse",
                GLib.Variant("(bs)", (success, reason)),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
        except GLib.Error as error:
            print(f"wsctl: could not answer GNOME end-session request: {error}", file=sys.stderr, flush=True)

    def _inhibit_delay_seconds(self) -> float:
        """Read logind's InhibitDelayMaxUSec; fall back to the systemd default."""
        connection = self._system_connection
        if connection is None:
            return DEFAULT_INHIBIT_DELAY_SECONDS
        try:
            reply = connection.call_sync(
                LOGIN1_BUS_NAME,
                LOGIN1_OBJECT,
                LOGIN1_PROPERTIES_INTERFACE,
                "Get",
                GLib.Variant("(ss)", (LOGIN1_MANAGER_INTERFACE, "InhibitDelayMaxUSec")),
                GLib.VariantType.new("(v)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            value = reply.unpack()[0]
            if isinstance(value, GLib.Variant):
                value = value.unpack()
            return float(value) / 1_000_000
        except (GLib.Error, TypeError, ValueError):
            return DEFAULT_INHIBIT_DELAY_SECONDS

    def _final_save_command(self) -> list[str]:
        return [str(self.bin_dir / "wsctl"), "lifecycle", "checkpoint", "--auto", "--final"]

    def _start_final_save(self, trigger: str) -> None:
        """Start the one bounded final save of this shutdown attempt."""
        if self._final_started:
            return
        self._final_started = True
        if not write_marker(trigger):
            print("wsctl: could not record the session end; periodic checkpoints are not paused",
                  file=sys.stderr, flush=True)
        budget = final_save_budget(self._inhibit_delay_seconds())
        self._final_started_at = time.monotonic()
        self._final_timed_out = False
        print(
            f"wsctl: final save started; trigger={trigger}; budget={budget:.1f}s",
            flush=True,
        )
        try:
            process = subprocess.Popen(self._final_save_command(), start_new_session=True)
        except OSError as error:
            print(f"wsctl: could not start the final save: {error}", file=sys.stderr, flush=True)
            print("wsctl: final save finished; rc=127; elapsed=0.0s", flush=True)
            self._final_finished_cleanup()
            return
        self._final_process = process
        GLib.child_watch_add(
            GLib.PRIORITY_DEFAULT, process.pid, self._final_child_exited, None,
        )
        self._final_deadline_source = GLib.timeout_add(
            int(budget * 1000), self._final_deadline,
        )

    def _final_elapsed(self) -> float:
        return time.monotonic() - self._final_started_at

    def _final_child_exited(self, pid: int, status: int, _data: object = None) -> None:
        process = self._final_process
        if process is None or process.pid != pid:
            return
        returncode = os.waitstatus_to_exitcode(status)
        process.returncode = returncode
        if not self._final_timed_out:
            print(
                f"wsctl: final save finished; rc={returncode}; "
                f"elapsed={self._final_elapsed():.1f}s",
                flush=True,
            )
        self._final_finished_cleanup()

    def _final_deadline(self) -> bool:
        """Stop a final save that outlived its budget, without blocking GLib."""
        self._final_deadline_source = None
        process = self._final_process
        if process is None:
            return GLib.SOURCE_REMOVE
        self._final_timed_out = True
        print(
            f"wsctl: final save stopped at deadline; elapsed={self._final_elapsed():.1f}s",
            flush=True,
        )
        self._signal_final_group(signal.SIGTERM)
        self._final_kill_source = GLib.timeout_add(
            int(FINAL_SAVE_KILL_GRACE_SECONDS * 1000), self._final_kill,
        )
        return GLib.SOURCE_REMOVE

    def _final_kill(self) -> bool:
        self._final_kill_source = None
        self._signal_final_group(signal.SIGKILL)
        self._final_finished_cleanup()
        return GLib.SOURCE_REMOVE

    def _signal_final_group(self, signum: int) -> None:
        process = self._final_process
        if process is None:
            return
        try:
            os.killpg(process.pid, signum)
        except (ProcessLookupError, PermissionError):
            pass

    def _final_finished_cleanup(self) -> None:
        """Release the delay lock and answer GNOME once the save is over."""
        for source in (self._final_deadline_source, self._final_kill_source):
            if source is not None:
                GLib.source_remove(source)
        self._final_deadline_source = None
        self._final_kill_source = None
        self._final_process = None
        self._release_delay_inhibitor(announce=True)
        if self._rearm_after_final:
            # The shutdown was cancelled while the save ran.
            self._rearm_after_final = False
            self._final_started = False
            clear_marker()
            self._acquire_delay_inhibitor()
        if self._end_session_pending:
            self._end_session_pending = False
            self._respond(True)
        if self._quit_after_final:
            self.loop.quit()

    @property
    def _final_running(self) -> bool:
        return self._final_started and (
            self._final_process is not None or self._final_kill_source is not None
        )

    def _reset_final_save(self) -> None:
        """Forget a finished final save after a cancelled shutdown."""
        self._end_session_pending = False
        if self._final_running:
            self._rearm_after_final = True
            return
        self._final_started = False
        clear_marker()
        self._acquire_delay_inhibitor()

    def _on_prepare_for_shutdown(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        _signal_name: str,
        parameters: GLib.Variant,
        _user_data: object,
    ) -> None:
        self.handle_prepare_for_shutdown(bool(parameters.unpack()[0]))

    def handle_prepare_for_shutdown(self, active: bool) -> None:
        print(f"wsctl: logind PrepareForShutdown({str(active).lower()})", flush=True)
        if active:
            self._start_final_save("prepare-for-shutdown")
        else:
            self._reset_final_save()

    def _on_signal(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        signal_name: str,
        _parameters: GLib.Variant,
        _user_data: object,
    ) -> None:
        self.handle_signal(signal_name)

    def handle_signal(self, signal_name: str) -> None:
        """Answer GNOME session signals; never refuse or cancel a shutdown."""
        if signal_name not in {"QueryEndSession", "EndSession", "CancelEndSession", "Stop"}:
            return
        print(f"wsctl: GNOME {signal_name}", flush=True)
        if signal_name == "QueryEndSession":
            self._respond(True)
            # Applications quit at EndSession, so save while their windows remain.
            # A cancelled end of the session re-arms the agent.
            self._start_final_save("query-end-session")
        elif signal_name == "EndSession":
            # Covers a logout and any order of the GNOME and logind signals.
            self._start_final_save("end-session")
            if self._final_running:
                self._end_session_pending = True
            else:
                self._respond(True)
        elif signal_name == "CancelEndSession":
            self._reset_final_save()
        elif signal_name == "Stop":
            # Do not cut a running final save short.
            self.stop()

    def stop(self) -> bool:
        if self._final_running:
            # Let the bounded final save finish; its cleanup quits the loop.
            self._quit_after_final = True
            return GLib.SOURCE_REMOVE
        self.loop.quit()
        return GLib.SOURCE_REMOVE


def _bin_dir() -> Path:
    configured = os.environ.get("WSCTL_BIN_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home() / ".local" / "bin"
