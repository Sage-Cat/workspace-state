import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from workspace_state import vscode
from workspace_state.util import CommandError


IDENTITY = {"connector": "DP-1", "edid_hash": "display"}
PLACEMENT = {
    "workspace": 0, "workspace_name": "Work", "monitor": 0,
    "monitor_intent": IDENTITY, "monitor_identity": IDENTITY,
    "monitor_geometry": {"x": 0, "y": 0, "width": 1920, "height": 1080},
    "geometry": {"x": 10, "y": 20, "width": 900, "height": 700},
    "geometry_relative": {"x": 10, "y": 20, "width": 900, "height": 700},
    "state": "normal",
}


def project(kind="folder", uri="file:///home/example/Projects/demo", *, instance="one",
            profile_id="default", profile_name="Default", user_data_dir="/tmp/code-data",
            dirty_count=0, hot_exit="on", workspace_file=None, remote_name=None):
    folders = [] if kind in {"empty", "workspace", "untitled"} else [{"uri": uri, "name": Path(uri).name or "demo"}]
    return {
        "kind": kind, "workspace_file": workspace_file, "folders": folders,
        "editor_uris": [], "dirty_count": dirty_count,
        "profile": {"id": profile_id, "name": profile_name},
        "user_data_dir": user_data_dir, "remote_name": remote_name,
        "window_key": instance, "hot_exit": hot_exit,
        "placement": dict(PLACEMENT),
    }


def record(*items):
    return {"provider": "vscode", "version": 1, "windows": list(items)}


class VscodeTests(unittest.TestCase):
    def test_codium_and_legacy_code_are_distinct_products(self):
        code = project()
        codium = {**code, "product": "codium"}
        self.assertEqual(vscode._identity(code), vscode._identity({**code, "product": "code"}))
        self.assertNotEqual(vscode._identity(code), vscode._identity(codium))
        self.assertEqual(vscode._command(code)[0], "/usr/bin/code")
        self.assertEqual(vscode._command(codium)[0], "/usr/bin/codium")
        with self.assertRaises(ValueError):
            vscode.validate_vscode(record(codium))
        vscode.validate_vscode({**record(codium), "version": 2})
        for bad in ("/tmp/custom", None, ["codium"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                vscode.validate_vscode({**record({**code, "product": bad}), "version": 2})

    def test_native_product_binds_an_old_companion_to_a_verified_image(self):
        window = {"id": 1, "pid": 123, "app_ids": ["com.visualstudio.codeoss"], "wm_class": "com.visualstudio.CodeOSS"}
        self.assertEqual(vscode.matching_windows({"windows": [window]}), [window])
        state = {"workspace_file": None, **project()}
        with patch.object(vscode, "_verify_native_image") as verify:
            bound = vscode._bound_project_state(state, window)
            self.assertEqual(vscode._project(bound)["product"], "codium")
            verify.assert_called_once_with(window, "codium")
            with self.assertRaisesRegex(CommandError, "disagree"):
                vscode._bound_project_state({**state, "product": "code"}, window)
        with patch.object(vscode, "_verify_native_image", side_effect=CommandError("untrusted")):
            with self.assertRaisesRegex(CommandError, "untrusted"):
                vscode._bound_project_state(state, window)
        with patch.object(vscode, "_trusted_executable", return_value=True), patch.object(Path, "samefile", return_value=False):
            with self.assertRaisesRegex(CommandError, "executable"):
                vscode._verify_native_image(window, "codium")

    def test_codium_capture_uses_version_two_and_native_identity(self):
        native = {**PLACEMENT, "id": 3, "pid": 123, "app_id": "com.visualstudio.CodeOSS"}
        shell = {"available": True, "windows": [native], "workspaces": [{"index": 0, "name": "Work"}]}
        state = {**project(), "instance": "one", "shell": native, "product": "codium"}
        with patch.object(vscode._LiveWindows, "get", return_value=[state]):
            saved = vscode.capture_vscode(shell, include_native_ids=True, native_window_ids=frozenset({3}))
        self.assertEqual(saved["version"], 2)
        self.assertEqual(saved["windows"][0]["product"], "codium")
        self.assertEqual(saved["windows"][0]["_native_id"], 3)

    def test_codium_refuses_an_alias_of_a_live_code_user_data_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "profile"
            root.mkdir()
            alias = root.with_name("alias")
            alias.symlink_to(root, target_is_directory=True)
            with self.assertRaisesRegex(CommandError, "another editor"):
                vscode._check_product_scope({**project(user_data_dir=str(alias)), "product": "codium"},
                                            [project(user_data_dir=str(root))])

    def test_validation_rejects_control_credentials_and_dangerous_uri(self):
        for uri in ("file:///tmp/x?query", "file://user:password@host/x", "file:///tmp/x\n"):
            with self.subTest(uri=uri):
                with self.assertRaises(ValueError):
                    vscode.validate_vscode(record(project(uri=uri)))
        with self.assertRaises(ValueError):
            vscode.validate_vscode(record(project(uri="file://relative/x")))

    def test_lifecycle_cold_start_reads_application_jsonc_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            settings = Path(temporary) / "User" / "settings.json"
            settings.parent.mkdir()
            settings.write_text("""{
                // Saved by the Settings editor
                "unrelated.value": "https://example.test/a/*not-a-comment*/",
                "window.restoreWindows": "none", /* parked windows stay closed */
            }""")
            vscode._verify_scoped_cold_start(temporary)
            for document in ('{"window.restoreWindows": "preserve", "window.restoreWindows": "none"}', '{,}'):
                settings.write_text(document)
                with self.subTest(document=document), self.assertRaisesRegex(CommandError, "restoreWindows='none'"):
                    vscode._verify_scoped_cold_start(temporary)

    def test_lifecycle_cold_start_requires_an_explicit_none_setting(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = root / "User" / "settings.json"
            settings.parent.mkdir()
            with self.assertRaisesRegex(CommandError, "Lifecycle cold launch"):
                vscode._verify_scoped_cold_start(str(root))
            for content in ('{}', '{"window.restoreWindows":"all"}', '{"window.restoreWindows":"none","window":{"restoreWindows":"one"}}'):
                settings.write_text(content)
                with self.subTest(content=content), self.assertRaisesRegex(CommandError, "Lifecycle cold launch"):
                    vscode._verify_scoped_cold_start(str(root))
            settings.write_text('{"window.restoreWindows":"none"}')
            vscode._verify_scoped_cold_start(str(root))

    def test_same_basename_folders_match_by_uri(self):
        a = project(uri="file:///home/example/a/demo")
        b = project(uri="file:///home/example/b/demo")
        self.assertNotEqual(vscode._identity(a), vscode._identity(b))

    def test_capture_incomplete_refuses_wrong_success(self):
        shell = {"available": True, "windows": [{"id": 1, "app_id": "code"}], "workspaces": [{"index": 0, "name": "Work"}]}
        with patch.object(vscode._LiveWindows, "get", return_value=[]):
            with self.assertRaises(CommandError):
                vscode.capture_vscode(shell)

    def test_dirty_editor_with_hot_exit_off_fails(self):
        state = {"instance": "one", "profile": {"id": "default", "name": "Default"}, "user_data_dir": "/tmp/code", "folders": [{"uri": "file:///tmp/demo", "name": "demo"}], "workspace_file": None, "editor_uris": [], "dirty_count": 1, "hot_exit": "off"}
        native = {"id": 1, "app_id": "code", "workspace": 0, "monitor": 0, "state": "normal", "geometry": PLACEMENT["geometry"]}
        with patch.object(vscode._LiveWindows, "get", return_value=[{**state, "shell": native}]):
            with self.assertRaises(CommandError):
                vscode.capture_vscode({"available": True, "windows": [native], "workspaces": [{"index": 0, "name": "Work"}]})

    def test_volatile_project_is_only_storage_cleared_at_reboot(self):
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/4242"}):
            self.assertTrue(vscode.volatile_project(project(uri="file:///tmp/tool/scratch")))
            self.assertTrue(vscode.volatile_project(project(uri="file:///dev/shm/scratch")))
            self.assertTrue(vscode.volatile_project(project(uri="file:///run/user/4242/scratch")))
            self.assertTrue(vscode.volatile_project(project(kind="workspace", workspace_file="file:///tmp/a.code-workspace")))
            self.assertFalse(vscode.volatile_project(project()))
            self.assertFalse(vscode.volatile_project(project(uri="file:///var/tmp/kept")))
            self.assertFalse(vscode.volatile_project(project(uri="file:///tmpdir/kept")))
            self.assertFalse(vscode.volatile_project(project(kind="empty")))
            self.assertFalse(vscode.volatile_project(project(uri="vscode-remote://ssh-remote+host/tmp/x",
                                                             remote_name="ssh-remote")))
            mixed = project(uri="file:///tmp/tool/scratch")
            mixed["folders"].append({"uri": "file:///home/example/Projects/demo", "name": "demo"})
            self.assertFalse(vscode.volatile_project(mixed))

    def test_capture_skips_windows_on_folders_cleared_at_reboot(self):
        base = {"profile": {"id": "default", "name": "Default"}, "user_data_dir": "/home/example/.config/Code",
                "workspace_file": None, "editor_uris": [], "dirty_count": 0, "hot_exit": "onExit"}
        kept = {**base, "window_key": "kept", "folders": [{"uri": "file:///home/example/Projects/demo", "name": "demo"}]}
        scratch = {**base, "window_key": "scratch", "folders": [{"uri": "file:///tmp/tool/scratch", "name": "scratch"}]}
        natives = [{**PLACEMENT, "id": index, "app_id": "code"} for index in (1, 2)]
        with patch.object(vscode._LiveWindows, "get", return_value=[{**kept, "shell": natives[0]},
                                                                    {**scratch, "shell": natives[1]}]):
            captured = vscode.capture_vscode({"available": True, "windows": natives,
                                              "workspaces": [{"index": 0, "name": "Work"}]})
        self.assertEqual([item["window_key"] for item in captured["windows"]], ["kept"])

    def test_identification_releases_in_finally(self):
        state = {"instance": "one", "endpoint": Path("/tmp/one.sock")}
        with patch.object(vscode, "_request", side_effect=[{"token": "bad"}, CommandError("release failed")]) as request, patch.object(vscode, "capture_shell", return_value={"windows": [], "available": True}):
            with self.assertRaises(CommandError):
                vscode._LiveWindows()._identify(state, time.monotonic() + 1)
        self.assertEqual(request.call_args_list[-1].args[:2], (state["endpoint"], "release"))

    def test_profile_identity_is_part_of_project_identity(self):
        self.assertNotEqual(vscode._identity(project(profile_id="one")), vscode._identity(project(profile_id="two")))

    def test_remote_identity_is_part_of_project_identity(self):
        self.assertNotEqual(vscode._identity(project(remote_name="ssh-1")), vscode._identity(project(remote_name="ssh-2")))

    def test_private_endpoint_permissions_are_checked(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "vscode"
            root.mkdir(mode=0o700)
            endpoint = root / ("a" * 32 + ".sock")
            endpoint.touch(mode=0o600)
            with patch.object(vscode, "runtime_root", return_value=root), patch.object(vscode, "_request", wraps=vscode._request):
                with self.assertRaises(CommandError):
                    vscode._request(endpoint, "state")


class SwitchPolicyTests(unittest.TestCase):
    def state(self, blockers, **fields):
        return {**project(), "instance": "one", "capabilities": ["workspace_switch", "switch_policy"],
                "switch_blockers": blockers, "unsupported_editors": 5, "dirty_count": 0, **fields}

    def test_policy_is_read_only_from_a_companion_that_declares_it(self):
        legacy = {"capabilities": ["workspace_switch"], "switch_blockers": [{"kind": "unsaved", "label": "a"}]}
        self.assertIsNone(vscode.switch_blockers(legacy))
        self.assertEqual(vscode.switch_blockers(self.state([])), [])
        self.assertEqual(vscode.switch_blockers(self.state([{"kind": "terminal", "label": "bash", "reason": "command running"}])),
                         [{"kind": "terminal", "label": "bash", "reason": "command running"}])
        for bad in (None, "x", [{"kind": "other", "label": "a"}], [{"kind": "unsaved"}], [1]):
            self.assertEqual(vscode.switch_blockers(self.state(bad))[0]["kind"], "unverified")

    def close_check(self, state, saved):
        with patch.object(vscode, "_request", return_value=state), patch.object(vscode, "runtime_root", return_value=Path("/x")):
            vscode.verify_switch_close({**saved, "_vscode_instance": "one"})

    def test_close_is_allowed_with_previews_and_blocked_by_the_current_policy_only(self):
        saved = project()
        self.close_check(self.state([]), saved)  # five non-text editors do not block
        for kind in ("unsaved", "untitled", "terminal"):
            with self.subTest(kind=kind), self.assertRaisesRegex(CommandError, "editors changed"):
                self.close_check(self.state([{"kind": kind, "label": "x", "reason": ""}]), saved)

    def lifecycle_state(self, **overrides):
        return self.state([], **{"capabilities": ["workspace_switch", "switch_policy", "lifecycle_close"],
                                "unsupported_editors": 0, "terminal_count": 0,
                                "workspace_launch_markers": [], **overrides})

    def test_strict_lifecycle_close_rejects_unverified_or_unrecorded_work(self):
        native = {"id": 1, "pid": 123, "app_id": "code"}
        saved = {**project(), "_native_id": 1, "_vscode_instance": "one"}
        with patch.object(vscode, "capture_shell", return_value={"available": True, "windows": [native]}), \
                patch.object(vscode, "_verify_native_image"), patch.object(vscode, "_verify_scoped_cold_start") as policy, \
                patch.object(vscode, "_request") as request:
            request.return_value = self.lifecycle_state()
            vscode.verify_switch_close(saved, strict=True)
            policy.assert_called_once_with(saved["user_data_dir"])
            for fields in ({"unsupported_editors": 1}, {"terminal_count": 1}, {"terminal_count": None},
                           {"dirty_count": 1}, {"switch_blockers": [{"kind": "terminal", "label": "job"}]},
                           {"capabilities": ["workspace_switch", "switch_policy"]}):
                with self.subTest(fields=fields), self.assertRaises(vscode.UnsafeEditorState):
                    request.return_value = self.lifecycle_state(**fields)
                    vscode.verify_switch_close(saved, strict=True)

    def test_strict_capture_blocks_before_a_close_recipe_is_published(self):
        native = {**PLACEMENT, "id": 1, "pid": 123, "app_id": "code"}
        shell = {"available": True, "windows": [native], "workspaces": [{"index": 0, "name": "Work"}]}
        with patch.object(vscode._LiveWindows, "get") as live, patch.object(vscode, "_verify_native_image"), \
                patch.object(vscode, "_verify_scoped_cold_start") as policy:
            live.return_value = [{**self.lifecycle_state(), "instance": "one", "shell": native}]
            captured = vscode.capture_vscode(shell, include_native_ids=True, strict_close=True)
            self.assertEqual(captured["windows"][0]["_native_id"], 1)
            policy.assert_called_once_with(captured["windows"][0]["user_data_dir"])
            policy.side_effect = CommandError("cold launch unsafe")
            with self.assertRaisesRegex(CommandError, "cold launch unsafe"):
                vscode.capture_vscode(shell, include_native_ids=True, strict_close=True)
            policy.side_effect = None
            live.return_value = [{**self.lifecycle_state(terminal_count=1), "instance": "one", "shell": native}]
            with self.assertRaisesRegex(vscode.UnsafeEditorState, "integrated terminals"):
                vscode.capture_vscode(shell, include_native_ids=True, strict_close=True)
            live.return_value = [{**self.lifecycle_state(folders=[]), "instance": "one", "shell": native}]
            with self.assertRaisesRegex(vscode.UnsafeEditorState, "folder or workspace"):
                vscode.capture_vscode(shell, include_native_ids=True, strict_close=True)

    def test_close_compares_text_files_while_editor_uris_may_hold_diff_operands(self):
        saved = {**project(), "editor_uris": ["file:///example/a.md"], "_text_editor_uris": ["file:///example/a.md"]}
        wide = self.state([], editor_uris=["file:///example/a.md", "file:///example/old.md"],
                          text_editor_uris=["file:///example/a.md"])
        self.close_check(wide, saved)
        with self.assertRaisesRegex(CommandError, "editors changed"):
            self.close_check({**wide, "text_editor_uris": []}, saved)

    def test_a_companion_without_the_policy_still_blocks_on_non_text_editors(self):
        saved = project()
        legacy = {key: value for key, value in self.state([]).items() if key != "switch_blockers"}
        legacy["capabilities"] = ["workspace_switch"]
        legacy["unsupported_editors"] = 0
        self.close_check(legacy, saved)
        legacy["unsupported_editors"] = 1
        with self.assertRaisesRegex(CommandError, "editors changed"):
            self.close_check(legacy, saved)

    def test_editor_list_keeps_its_meaning_and_text_files_have_their_own_list(self):
        old = {"kind": "empty", "editor_uris": ["file:///example/a.md"]}
        self.assertEqual(vscode.saved_text_editors(old), ["file:///example/a.md"])
        new = {"editor_uris": ["file:///example/a.md", "untitled:Untitled-1"], "_text_editor_uris": ["file:///example/a.md"]}
        self.assertEqual(vscode.saved_text_editors(new), ["file:///example/a.md"])
        self.assertEqual(vscode._live_text_editors({"editor_uris": ["file:///x"], "text_editor_uris": []}), set())
        self.assertEqual(vscode._live_text_editors({"editor_uris": ["file:///x"]}), {"file:///x"})


class EmptyWindowTests(unittest.TestCase):
    def empty(self, editor_uris, text, dirty=0):
        return {"kind": "empty", "folders": [], "workspace_file": None, "placement": {"workspace_name": "Alpha"},
                "editor_uris": editor_uris, "_text_editor_uris": text, "dirty_count": dirty, "user_data_dir": "/example/code",
                "profile": {"id": "default", "name": "Default"}, "remote_name": None, "_supports_workspace_switch": True,
                "_switch_blockers": [], "_unsupported_editors": None}

    def test_non_text_tabs_do_not_block_off_or_on_for_a_window_without_a_folder(self):
        from workspace_state import workspace_switch as switch
        relaunched = self.empty([], [])
        for name, uris in (("untitled", ["untitled:Untitled-1"]),
                           ("diff", ["file:///example/old.md", "file:///example/new.md"]),
                           ("preview", ["file:///example/image.png"])):
            item = self.empty(uris, [])
            with self.subTest(name):
                self.assertEqual(switch._vscode_problems(item), [])
                self.assertEqual(vscode._identity(item), vscode._identity(relaunched))

    def test_text_files_and_unsaved_state_still_guard_an_empty_window(self):
        from workspace_state import workspace_switch as switch
        files = self.empty(["file:///example/a.md"], ["file:///example/a.md"])
        self.assertTrue(switch._vscode_problems(files))
        self.assertNotEqual(vscode._identity(files), vscode._identity(self.empty([], [])))
        self.assertNotEqual(vscode._identity(self.empty([], [], dirty=1)), vscode._identity(self.empty([], [])))

    def test_the_text_editor_list_is_validated(self):
        item = self.empty([], [])
        vscode._validate_project(item)
        for bad in ("file:///x", [1], ["untitled:Untitled-1"], ["file:///x"] * 600):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                vscode._validate_project({**item, "_text_editor_uris": bad})

    def test_a_record_from_before_the_text_list_keeps_its_pending_key(self):
        from workspace_state import pending
        new = {**vscode._project({"profile": {"id": "default", "name": "Default"}, "user_data_dir": "/example/code",
                                  "workspace_file": None, "folders": [], "dirty_count": 0,
                                  "editor_uris": ["untitled:Untitled-1"], "text_editor_uris": []})}
        old = {key: value for key, value in new.items() if key != "_text_editor_uris"}
        self.assertEqual(pending.vscode_key(new), pending.vscode_key(old))

    def test_live_state_carries_the_text_list_into_the_identity(self):
        state = {"profile": {"id": "default", "name": "Default"}, "user_data_dir": "/example/code", "folders": [],
                 "workspace_file": None, "editor_uris": ["untitled:Untitled-1"], "text_editor_uris": [], "dirty_count": 0}
        self.assertEqual(vscode._identity(vscode._project(state)), vscode._identity(self.empty([], [])))


if __name__ == "__main__":
    unittest.main()
