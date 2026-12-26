"""Categories that capture and restore a recipe of their own, one descriptor each.

A descriptor names the stage and the snapshot key, and wraps the existing
capture and restore functions. Each wrapper looks its function up on the
defining module at call time, so a test patches that module.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Any, Callable

from . import desktop, file_manager, social_apps, steps, vscode


@dataclass(frozen=True)
class Provider:
    name: str  # login stage and CLI category
    snapshot_key: str
    label: str  # as capture problems name it
    # capture(shell, exact ids, scoped ids) -> recipe
    capture: Callable[[dict[str, Any], dict[str, Any], dict[str, Any]], dict[str, Any]]
    # restore(snapshot, args, reporter, switch options) -> count
    restore: Callable[[dict[str, Any], argparse.Namespace, Callable[..., None], dict[str, Any]], int]
    # Set for a category whose recipe can name cloud storage: startup defers it
    # until the drives are mounted. `noun` is one saved item, in the messages.
    needs_storage: Callable[[dict[str, Any] | None], bool] | None = None
    noun: str = ""


def _capture_social(shell, exact_ids, scoped_ids):
    return social_apps.capture_social_apps(shell, **exact_ids, **scoped_ids)


def _restore_social(snapshot, args, reporter, switch_options):
    return steps.restore_rows("social-apps", social_apps.rows(snapshot.get("social_apps"), workspace=args.workspace),
                              dry_run=args.dry_run, place=not args.no_place, reporter=reporter,
                              desk=switch_desk(args.workspace, **switch_options))


def switch_desk(workspace: str | None, *, workspace_switch: bool = False,
                excluded_windows: frozenset[int] = frozenset()) -> steps.Desktop | None:
    """The desktop of an older `wsctl workspace on`: windows of the other workspaces are not its own."""
    if not workspace_switch:
        return None
    desk = steps.Desktop(others={name for name in desktop.workspace_names() if name != workspace})
    for window_id in excluded_windows:
        desk.claim(window_id)
    return desk


def _capture_file_manager(shell, exact_ids, scoped_ids):
    return file_manager.capture_file_manager(shell, **exact_ids, **scoped_ids)


def _restore_file_manager(snapshot, args, reporter, switch_options):
    return steps.restore_rows("file-manager", file_manager.rows(snapshot.get("file_manager"), workspace=args.workspace),
                              dry_run=args.dry_run, place=not args.no_place, reporter=reporter,
                              desk=switch_desk(args.workspace, **switch_options))


def _file_manager_needs_storage(record):
    return file_manager.needs_storage(record)


def _capture_vscode(shell, exact_ids, scoped_ids):
    return vscode.capture_vscode(shell, **exact_ids, **scoped_ids)


def _restore_vscode(snapshot, args, reporter, switch_options):
    blocked = snapshot.get("_workspace_switch_blocked_vscode_scopes")
    return vscode.restore_vscode(
        snapshot.get("vscode"), dry_run=args.dry_run,
        no_place=args.no_place, workspace=args.workspace,
        reporter=reporter, timeout=30, **switch_options,
        **({"switch_token": args.switch_token} if switch_options else {}),
        **({"strict": True, "resume_only": getattr(args, "vscode_resume_only", False),
            "resume_epoch": getattr(args, "vscode_resume_epoch", None),
            "previous_handoff": getattr(args, "vscode_previous_handoff", None),
            "retain_launch_record": True} if getattr(args, "lifecycle", False) else {}),
        **({"blocked_native_scopes": blocked} if blocked else {}))


def _vscode_needs_storage(record):
    return vscode.needs_storage(record)


PROVIDERS = (
    Provider("social-apps", "social_apps", "desktop app", _capture_social, _restore_social),
    Provider("file-manager", "file_manager", "file manager", _capture_file_manager, _restore_file_manager,
             _file_manager_needs_storage, "file manager window"),
    Provider("vscode", "vscode", "VS Code", _capture_vscode, _restore_vscode,
             _vscode_needs_storage, "VS Code workspace"),
)
BY_NAME = {provider.name: provider for provider in PROVIDERS}
