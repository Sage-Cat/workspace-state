from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state.browser import profile_socket_path
from workspace_state.checkpoint import migrate
from workspace_state.cli import parser
from workspace_state import storage
from workspace_state.capture import ROLLOUT_RE, _open_rollout_sessions, _parse_proc_stat
from workspace_state.desktop import capture_shell, desktop_topology_signature
from workspace_state.native_host import (
    _acquire_profile_lock,
    _prepare_listener,
    _resolved_profile,
    _socket_identity,
    _unlink_owned_socket,
    decode_native_messages,
    encode_native_message,
    serve,
)
from workspace_state.restore import _tmux_exists, terminal_command
from workspace_state.util import launch_graphical_service


class GraphicalServiceTests(unittest.TestCase):
    @patch("workspace_state.util.subprocess.run")
    def test_gui_process_tree_outlives_the_finite_restore_worker(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "", "")

        unit = launch_graphical_service(["/usr/bin/example", "--flag"], "example gui")

        invocation = run.call_args.args[0]
        self.assertRegex(unit, r"^wsctl-app-example-gui-[0-9a-f]{8}\.service$")
        self.assertIn("--property=ExitType=cgroup", invocation)
        self.assertIn("--property=PartOf=graphical-session.target", invocation)
        self.assertIn("--property=KillMode=mixed", invocation)
        self.assertIn("--property=After=graphical-session.target org.gnome.Shell@wayland.service", invocation)
        self.assertTrue(any(value.startswith("--property=ExecStop=/usr/bin/python3 -I ")
                            and value.endswith(f'graphical_stop.py" {unit}') for value in invocation))
        self.assertEqual(invocation[-3:], ["--", "/usr/bin/example", "--flag"])


class GracefulGraphicalServiceTests(unittest.TestCase):
    @patch("workspace_state.util.subprocess.run")
    def test_a_graceful_launch_terminates_the_whole_group_before_any_kill(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "", "")
        launch_graphical_service(["/usr/bin/example"], "trilium", graceful=True,
                                 environment={"TRILIUM_ELECTRON_FLAGS": "--new-window"})
        invocation = run.call_args.args[0]
        self.assertIn("--property=KillMode=control-group", invocation)
        self.assertIn("--property=TimeoutStopSec=30s", invocation)
        self.assertNotIn("--property=KillMode=mixed", invocation)
        self.assertIn("--setenv=TRILIUM_ELECTRON_FLAGS=--new-window", invocation)
        launch_graphical_service(["/usr/bin/example"], "other")
        plain = run.call_args.args[0]
        self.assertIn("--property=KillMode=mixed", plain)
        self.assertIn("--property=TimeoutStopSec=10s", plain)


class MonitorIdentityTests(unittest.TestCase):
    def test_capture_shell_uses_gnome_winctl_json_contract(self):
        payload = {
            "capabilities": ["list_windows", "place_window"],
            "monitors": [{"index": 0, "identity": {"serial": "ABC"}}],
            "workspaces": [{"index": 0, "name": "Life"}],
            "windows": [],
        }
        with patch("workspace_state.desktop.run", return_value=json.dumps(payload)) as command:
            result = capture_shell()
        self.assertTrue(result["available"])
        self.assertEqual(result["monitors"][0]["identity"]["serial"], "ABC")
        command.assert_called_once_with(["gnome-winctl", "state", "--json"])

    def test_topology_signature_includes_workspace_names(self):
        first = {
            "monitors": [{"index": 0, "connector": "DP-1"}],
            "workspaces": [{"index": 0, "name": "Life"}],
        }
        second = {**first, "workspaces": [{"index": 0, "name": "Work"}]}
        self.assertNotEqual(
            desktop_topology_signature(first),
            desktop_topology_signature(second),
        )


class NativeMessagingTests(unittest.TestCase):
    def test_profile_lock_allows_only_one_native_host(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": directory}, clear=False,
        ):
            first = _acquire_profile_lock("Default")
            try:
                with self.assertRaisesRegex(RuntimeError, "already connected"):
                    _acquire_profile_lock("Default")
            finally:
                os.close(first)
            replacement = _acquire_profile_lock("Default")
            os.close(replacement)

    def test_listener_replaces_an_unresponsive_stale_host(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": directory}, clear=False,
        ):
            path = Path(directory) / "workspace-state" / "chrome-21b111cbfe6e8fca.sock"
            path.parent.mkdir()
            stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stale.bind(str(path))
            stale.listen()
            stale_identity = _socket_identity(stale)
            listener, actual_path, identity = _prepare_listener("Default")
            try:
                self.assertEqual(actual_path, path)
                self.assertNotEqual(stale_identity, identity)
            finally:
                listener.close()
                _unlink_owned_socket(actual_path, identity)
                stale.close()

    def test_listener_preserves_a_responsive_host(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": directory}, clear=False,
        ):
            path = Path(directory) / "workspace-state" / "chrome-21b111cbfe6e8fca.sock"
            path.parent.mkdir()
            existing = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            existing.bind(str(path))
            existing.listen()

            def answer_ping():
                connection, _address = existing.accept()
                with connection:
                    connection.recv(65536)
                    connection.sendall(b'{"ok":true,"result":{"profile":"Default"}}\n')

            worker = threading.Thread(target=answer_ping)
            worker.start()
            try:
                with self.assertRaisesRegex(RuntimeError, "already connected"):
                    _prepare_listener("Default")
            finally:
                worker.join()
                existing.close()
                path.unlink()

    def test_old_host_cleanup_cannot_unlink_a_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "native.sock"
            old = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old.bind(str(path))
            old_identity = _socket_identity(old)
            path.unlink()
            replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            replacement.bind(str(path))
            try:
                _unlink_owned_socket(path, old_identity)
                self.assertTrue(path.exists())
            finally:
                replacement.close()
                path.unlink()
                old.close()

    def test_native_host_resolves_unconfigured_profile_from_signed_in_email(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / ".config/google-chrome"
            config.mkdir(parents=True)
            (config / "Local State").write_text(json.dumps({
                "profile": {"info_cache": {
                    "Default": {"user_name": "personal@example.com"},
                    "Profile 1": {"user_name": "work@example.com"},
                }},
            }))
            with patch("workspace_state.native_host.Path.home", return_value=home):
                self.assertEqual(_resolved_profile({
                    "profile": "Default",
                    "profileDirectory": "Default",
                    "profileEmail": "work@example.com",
                    "profileConfigured": False,
                }), ("Profile 1", "Profile 1"))

    def test_decodes_fragmented_and_consecutive_messages(self):
        first = encode_native_message({"hello": "world"})
        second = encode_native_message({"value": 2})
        buffer = bytearray(first[:3])
        self.assertEqual(decode_native_messages(buffer), [])
        buffer.extend(first[3:] + second)
        self.assertEqual(decode_native_messages(buffer), [{"hello": "world"}, {"value": 2}])
        self.assertEqual(buffer, bytearray())

    def test_manifest_key_matches_allowed_extension_origin(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "chrome-extension/manifest.json").read_text())
        public_key = base64.b64decode(manifest["key"])
        prefix = hashlib.sha256(public_key).digest()[:16].hex()
        extension_id = prefix.translate(str.maketrans("0123456789abcdef", "abcdefghijklmnop"))
        host_template = (root / "native-messaging/org.sagecat.workspace_state.json.in").read_text()
        self.assertIn(f"chrome-extension://{extension_id}/", host_template)

    def test_host_forwards_cli_request_and_extension_response(self):
        def read_native(stream):
            header = stream.read(4)
            self.assertEqual(len(header), 4)
            length = struct.unpack("=I", header)[0]
            return json.loads(stream.read(length))

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": directory}, clear=False,
        ):
            native_read, extension_write = os.pipe()
            extension_read, native_write = os.pipe()
            native_input = os.fdopen(native_read, "rb", buffering=0)
            native_output = os.fdopen(native_write, "wb", buffering=0)
            extension_input = os.fdopen(extension_read, "rb", buffering=0)
            extension_output = os.fdopen(extension_write, "wb", buffering=0)
            results = []
            thread = threading.Thread(
                target=lambda: results.append(serve(native_input, native_output)),
                daemon=True,
            )
            thread.start()
            extension_output.write(encode_native_message({"type": "hello", "profile": "Default"}))
            self.assertTrue(read_native(extension_input)["ok"])

            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(2)
            client.connect(str(profile_socket_path("Default")))
            client.sendall(b'{"action":"ping","payload":{}}\n')
            forwarded = read_native(extension_input)
            self.assertEqual(forwarded["action"], "ping")
            extension_output.write(encode_native_message({
                "id": forwarded["id"], "ok": True, "result": {"profile": "Default"},
            }))
            response = json.loads(client.recv(4096).split(b"\n", 1)[0])
            self.assertEqual(response["result"]["profile"], "Default")
            self.assertIn("revision", response["result"]["native_host_build"])
            client.close()
            extension_output.close()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(results, [0])
            extension_input.close()
            native_input.close()
            native_output.close()


class ProcessTests(unittest.TestCase):
    def test_proc_stat_allows_spaces_in_process_name(self):
        # Fields after the name begin with state, PPID, then 17 values before starttime.
        raw = "123 (tmux: client) S 42 " + "0 " * 17 + "987 0 0"
        self.assertEqual(_parse_proc_stat(raw), (42, 987))

    def test_rollout_name_exposes_session_id(self):
        name = "rollout-2026-08-04T20-00-00-11111111-1111-4111-8111-111111111111.jsonl"
        self.assertEqual(ROLLOUT_RE.fullmatch(name).group(1), "11111111-1111-4111-8111-111111111111")

    def _side_chat_process(self, root: Path, *, with_parent: bool) -> Path:
        root_id = "11111111-1111-4111-8111-111111111111"
        side_id = "33333333-3333-4333-8333-333333333333"
        sessions = root / "sessions/2026/08/04"
        sessions.mkdir(parents=True)
        parent = sessions / f"rollout-2026-08-04T20-00-00-{root_id}.jsonl"
        side = sessions / f"rollout-2026-08-04T20-02-00-{side_id}.jsonl"
        parent.write_text(json.dumps({
            "type": "session_meta",
            "payload": {"id": root_id, "session_id": root_id, "source": "cli"},
        }) + "\n")
        # Codex records a side chat with its own ID as session_id.
        side.write_text(json.dumps({
            "type": "session_meta",
            "payload": {"id": side_id, "session_id": side_id, "forked_from_id": root_id,
                        "attached_thread": True, "source": "cli", "thread_source": "tui_side_chat"},
        }) + "\n")
        descriptors = root / "proc/123/fd"
        descriptors.mkdir(parents=True)
        (descriptors / "3").symlink_to(side)
        if with_parent:
            (descriptors / "4").symlink_to(parent)
        return root / "proc"

    def test_open_side_chat_does_not_compete_with_its_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = self._side_chat_process(Path(directory), with_parent=True)
            self.assertEqual(_open_rollout_sessions(123, proc_root=proc),
                             {"11111111-1111-4111-8111-111111111111"})

    def test_open_side_chat_alone_names_no_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = self._side_chat_process(Path(directory), with_parent=False)
            self.assertEqual(_open_rollout_sessions(123, proc_root=proc), set())


    def test_a_subagent_belongs_to_the_conversation_that_started_it(self):
        root_id, child_id = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sessions, descriptors = root / "sessions/2026/08/04", root / "proc/123/fd"
            sessions.mkdir(parents=True)
            descriptors.mkdir(parents=True)
            started = {"subagent": {"thread_spawn": {"parent_thread_id": root_id, "depth": 1}}}
            for number, (identifier, source) in enumerate(((child_id, started), (root_id, "cli"))):
                rollout = sessions / f"rollout-2026-08-04T20-0{number}-00-{identifier}.jsonl"
                rollout.write_text(json.dumps({"type": "session_meta", "payload": {
                    "id": identifier, "session_id": root_id, "source": source}}) + "\n")
                (descriptors / str(number)).symlink_to(rollout)
                self.assertEqual({root_id}, _open_rollout_sessions(123, proc_root=root / "proc"))


class SnapshotTests(unittest.TestCase):
    def test_a_save_that_cannot_be_restored_is_refused(self):
        window = {"index": 1, "name": "broken", "layout": "layout", "panes": []}
        for broken in ({"sessions": [{"name": "work", "windows": [window]}], "terminals": [{"session": "work"}]},
                       {"sessions": [], "terminals": [], "browsers": {"google_chrome": {"profiles": [
                           {"profile": "Default", "windows": [{"tabs": "not-a-list"}]}]}}}):
            with self.subTest(broken=broken), self.assertRaisesRegex(ValueError, "invalid window"):
                storage.validate(migrate({"version": 1, "created_at": "2026-01-01T00:00:00+00:00", **broken}))


class RestoreTests(unittest.TestCase):
    def test_exact_numeric_tmux_session_target_has_colon(self):
        completed = type("Completed", (), {"returncode": 0})()
        with patch("workspace_state.restore.subprocess.run", return_value=completed) as mocked:
            self.assertTrue(_tmux_exists("1"))
        self.assertEqual(mocked.call_args.args[0], ["tmux", "has-session", "-t", "=1:"])

    def test_terminal_attach_uses_exact_numeric_session_target(self):
        self.assertIn("=1:", terminal_command("1"))


class RemovedCommandTests(unittest.TestCase):
    """The commands before the workspace lifecycle are gone, with their units and wrappers."""

    PROJECT = Path(__file__).resolve().parents[1]
    COMMANDS = {"save", "restore", "show", "forget", "workspace", "startup", "tmux"}

    def test_wsctl_knows_only_the_lifecycle_alerts_and_deployment(self):
        self.assertEqual(parser().parse_args(["lifecycle", "list"]).command, "lifecycle")
        for command in self.COMMANDS:
            with self.subTest(command=command), patch("sys.stderr"), self.assertRaises(SystemExit):
                parser().parse_args([command])

    def test_nothing_that_is_installed_calls_or_waits_for_them(self):
        files = [path for name in ("bin", "systemd", "config", "completions", "applications")
                 for path in (self.PROJECT / name).iterdir() if path.is_file()]
        self.assertGreater(len(files), 20)
        for path in files:
            text = path.read_text()
            for unit in ("wsctl-gnome-session", "wsctl-login-finalize", "wsctl-shutdown-finalize", "wsctl-tmux-shutdown",
                         "wsctl-checkpoint.", "wsctl-workspace-restored", "wsctl-startup", "wsctl-continuum"):
                self.assertNotIn(unit, path.name + text, path.name)
            self.assertNotRegex(text, rf"\bwsctl ({'|'.join(sorted(self.COMMANDS))})\b", path.name)


class ResumeWrapperTests(unittest.TestCase):
    def test_codex_restore_wrapper_returns_to_existing_shell_without_nesting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            codex = fake_bin / "codex"
            codex.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$TEST_CODEX_ARGS"\nexit 9\n')
            codex.chmod(0o755)
            shell_log = root / "shell.log"
            shell = fake_bin / "test-shell"
            shell.write_text(
                "#!/bin/sh\nprintf 'shell-preserved\\n' > \"$TEST_SHELL_LOG\"\n"
            )
            shell.chmod(0o755)
            wrapper = Path(__file__).parents[1] / "bin/wsctl-codex-resume"

            result = subprocess.run(
                [wrapper, "11111111-1111-4111-8111-111111111111"],
                env={
                    **os.environ,
                    "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    "SHELL": str(shell),
                    "TEST_SHELL_LOG": str(shell_log),
                    "TEST_CODEX_ARGS": str(root / "codex.args"),
                    "XDG_RUNTIME_DIR": str(root / "runtime"),
                    "CODEX_HOME": str(root / "codex-home"),
                },
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            self.assertEqual(result.returncode, 9)
            self.assertFalse(shell_log.exists())
            self.assertEqual((root / "codex.args").read_text().splitlines(), [
                "resume",
                "--no-alt-screen", "11111111-1111-4111-8111-111111111111",
            ])


if __name__ == "__main__":
    unittest.main()
