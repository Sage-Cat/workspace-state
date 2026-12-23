"""Narrow Kitty dashboard recovery without terminal command or layout replay.

A lifecycle checkpoint records only a proven foreground Agent Deck dashboard.
Managed dashboard launches have their own graphical service. Automatic native
closure is permitted only after verifying its single dashboard process tree.
"""
from __future__ import annotations

import copy
import grp
import os
import pwd
import re
import shutil
import time
import tomllib
import uuid
from collections import Counter
from pathlib import Path

from . import agent_deck, desktop, graphical_stop
from .capture import _children_map, _pane_process_chain, _process_identity, _same_foreground_terminal
from .file_manager import PLACEMENT_KEYS
from .provider_results import (EvidenceState, PhaseEvidence, ProviderEffectNotStarted, ProviderItemResult,
                               native_handoff_token, placement_accepted, placement_frame_matches)
from .util import (CommandError, WORKSPACE_LAUNCH_ENV, _launch_environment, environment_path,
                   launch_graphical_service, workspace_launch_matches)

# Dashboards start short-lived helper processes; a refusal must outlast them.
ATTEMPTS, RETRY_SECONDS = 3, .3
ALIASES = {"kitty", "kitty.desktop", "net.kovidgoyal.kitty", "net.kovidgoyal.kitty.desktop", "terminal-stack-kitty"}


def matches(window: dict) -> bool:
    aliases = {str(value).casefold() for value in window.get("app_ids", [])}
    aliases.update(str(window.get(field) or "").casefold() for field in ("app_id", "wm_class", "wm_class_instance"))
    return bool(aliases & ALIASES)


def _configuration() -> dict:
    path = environment_path("XDG_CONFIG_HOME", Path.home() / ".config") / "workspace-state/kitty-dashboard.toml"
    try:
        with path.open("rb") as stream:
            value = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise CommandError("Cannot read Kitty dashboard configuration") from error
    if (value.get("version") != 1 or value.keys() - {"version", "kitty_executable", "agent_deck_executable", "kitty_config_directory"}
            or any(not isinstance(entry, str) or not Path(entry).is_absolute()
                   for key, entry in value.items() if key != "version")):
        raise CommandError("Invalid Kitty dashboard configuration")
    return value


def _trusted_binary(candidate: str | Path, name: str) -> Path:
    """Use installed native images only, never a persisted command or wrapper."""
    try:
        path = Path(candidate).resolve(strict=True)
        if (path.name != name or not agent_deck._trusted_executable(path.stat())
                or any(not _trusted_directory(parent) for parent in path.parents)):
            raise ValueError("untrusted native path")
        with path.open("rb") as stream:
            if stream.read(4) != b"\x7fELF":
                raise ValueError("not a native executable")
        return path
    except (OSError, ValueError, RuntimeError) as error:
        raise CommandError(f"Cannot verify the installed {name} native executable") from error


def _trusted_directory(path: Path) -> bool:
    info = path.stat()
    if info.st_uid not in {0, os.getuid()} or info.st_mode & 0o002:
        return False
    if not info.st_mode & 0o020:
        return True
    # Ubuntu uses per-user primary groups. Group-writable installation parents
    # remain private only when the primary group has no other account members.
    if info.st_uid != os.getuid() or info.st_gid != os.getgid():
        return False
    try:
        group = grp.getgrgid(info.st_gid)
        account = pwd.getpwuid(os.getuid()).pw_name
        members = set(group.gr_mem) | {row.pw_name for row in pwd.getpwall() if row.pw_gid == info.st_gid}
    except (KeyError, OSError):
        return False
    return members == {account}


def _binaries(config: dict) -> tuple[Path, Path]:
    kitty = config.get("kitty_executable") or shutil.which("kitty")
    if not kitty:
        raise CommandError("Configure the installed Kitty executable for dashboard recovery")
    deck = config.get("agent_deck_executable")
    if not deck:
        # Some local installations deliberately launch an immutable version
        # through a trusted selection symlink instead of a CLI wrapper.
        selection = Path.home() / ".local/lib/agent-deck/current"
        deck = selection if selection.is_symlink() else agent_deck._required_executable()
    return _trusted_binary(kitty, "kitty"), _trusted_binary(deck, "agent-deck")


def _descendants(pid: int, children: dict[int, list[int]]) -> set[int]:
    seen = {pid}
    remaining = list(children.get(pid, ()))
    while remaining:
        child = remaining.pop()
        if child not in seen:
            seen.add(child)
            remaining.extend(children.get(child, ()))
    return seen - {pid}


def _same_image(pid: int, image: Path, proc_root: Path) -> bool:
    try:
        process = proc_root / str(pid)
        return process.stat().st_uid == os.getuid() and (process / "exe").samefile(image)
    except OSError:
        return False


def _dashboard_scope(pid: int, binary: Path, proc_root: Path) -> dict:
    """The executable plus actual open Agent Deck profile binds the flags."""
    process = proc_root / str(pid)
    if not _same_image(pid, binary, proc_root):
        raise CommandError("Agent Deck dashboard executable changed")
    try:
        original_image = (process / "exe").stat()
        command = (process / "cmdline").read_bytes()
        argv = [os.fsdecode(part) for part in command.removesuffix(b"\0").split(b"\0")]
        # An installed version may have argv[0] set to its selection symlink.
        # Only that same inode, or the ordinary agent-deck basename, is accepted.
        if Path(argv[0]).name != "agent-deck" and not (Path(argv[0]).is_absolute() and Path(argv[0]).samefile(binary)):
            raise ValueError("unexpected dashboard invocation")
        flags = agent_deck._dashboard_flags(argv[1:])
        profile = agent_deck._opened_profile(process)
        if (flags is None or not profile or flags.get("profile", profile) != profile or not flags.get("group")
                or not os.path.samestat(original_image, (process / "exe").stat())
                or (process / "cmdline").read_bytes() != command):
            raise ValueError("unverified dashboard invocation")
        scope = {"profile": profile, "group": flags["group"].replace(" ", "-")}
        agent_deck.validate_dashboard(scope)
        return scope
    except (OSError, ValueError, IndexError) as error:
        raise CommandError("Cannot identify one scoped Agent Deck dashboard") from error


def _owned_descendants(shell: dict, pid: int, kitty: Path, children: dict[int, list[int]],
                       proc_root: Path) -> tuple[set[int], set[int]]:
    """Separate independent native Kitty windows from this window's own panes."""
    descendants = _descendants(pid, children)
    all_windows = [*shell["windows"], *shell["other_windows"]]
    counts = Counter(row.get("pid") for row in all_windows)
    roots = {row["pid"] for row in shell["windows"] if row.get("pid") in descendants
             and counts[row["pid"]] == 1 and type(row.get("id")) is int
             and row.get("client_type") == "wayland" and row.get("sticky") is False
             and matches(row) and _same_image(row["pid"], kitty, proc_root)}
    nested = set()
    for root in roots:
        nested.update(_descendants(root, children))
    # The independent child roots themselves remain part of the witness, but
    # activity deeper in another native window cannot contaminate our pane.
    return descendants - roots - nested, roots - nested


def _observe_window(shell: dict, window: dict, binaries: tuple[Path, Path], children: dict[int, list[int]],
                    proc_root: Path) -> tuple[dict, dict, set[int]]:
    """Identify a single foreground dashboard, with no unrelated live pane processes."""
    kitty, deck = binaries
    pid, wid = window.get("pid"), window.get("id")
    if (not shell.get("available") or type(pid) is not int or pid <= 0 or type(wid) is not int
            or window.get("client_type") != "wayland" or window.get("sticky") is not False
            or not isinstance(shell.get("other_windows"), list)
            or sum(item.get("pid") == pid for item in [*shell["windows"], *shell["other_windows"]]) != 1
            or not _same_image(pid, kitty, proc_root)):
        raise CommandError("Kitty does not have an independently verified native window")
    descendants, boundaries = _owned_descendants(shell, pid, kitty, children, proc_root)
    identities = {child: _process_identity(child, proc_root) for child in descendants | boundaries | {pid}}
    if any(identity is None for identity in identities.values()):
        raise CommandError("Kitty process identity changed during observation")
    dashboards = [child for child in descendants if _same_image(child, deck, proc_root)]
    if len(dashboards) != 1:
        raise CommandError("Kitty does not contain exactly one identifiable Agent Deck dashboard")
    dashboard = dashboards[0]
    pane = dashboard
    if identities[pane].parent != pid:
        # A single ordinary shell is allowed between Kitty and the dashboard.
        pane = identities[pane].parent
        if (pane not in descendants or identities[pane].parent != pid
                or not any(_same_image(pane, Path("/usr/bin") / shell_name, proc_root)
                           for shell_name in ("bash", "zsh", "fish", "sh", "dash"))):
            raise CommandError("Kitty dashboard has no verified terminal parent")
    if (not _same_foreground_terminal(identities[dashboard], identities[pane])
            or _pane_process_chain(dashboard, pane, identities[pane], proc_root) is None):
        raise CommandError("Agent Deck is not the verified foreground terminal process")
    deck_children = _descendants(dashboard, children)
    for child in descendants - {pane, dashboard}:
        identity = identities[child]
        if (identity.parent == pid and identity.tty_number == 0
                and _same_image(child, kitty.with_name("kitten"), proc_root)):
            continue  # Kitty's own non-terminal helper.
        if child in deck_children and _same_image(child, Path("/usr/bin/tmux"), proc_root):
            try:
                if (proc_root / str(child) / "comm").read_text().strip() == "tmux: client":
                    continue  # Dashboard view; its server is not ours to stop.
            except OSError:
                pass
        raise CommandError("Kitty contains another pane or unverified task; leave the window open")
    scope = _dashboard_scope(dashboard, deck, proc_root)
    names = {item.get("index"): item.get("name") for item in shell["workspaces"]}
    placement = {key: copy.deepcopy(window[key]) for key in PLACEMENT_KEYS if key in window}
    placement["workspace_name"] = names.get(window.get("workspace"))
    return {"_native_id": wid, "dashboard": scope, "placement": placement}, identities, boundaries


def require_safe_close(shell: dict, window: dict, *, proc_root: Path = Path("/proc")) -> None:
    """An independent native child or an unverified pane prevents automatic closure."""
    for attempt in range(ATTEMPTS):
        try:
            return _require_safe_close(shell, window, proc_root)
        except (OSError, RuntimeError, ValueError):
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(RETRY_SECONDS)


def _require_safe_close(shell: dict, window: dict, proc_root: Path) -> None:
    binaries = _binaries(_configuration())
    children = _children_map(proc_root)
    _, identities, boundaries = _observe_window(shell, window, binaries, children, proc_root)
    if boundaries:
        raise CommandError("Kitty owns another independent native window; leave its parent open")
    latest = _children_map(proc_root)
    own, boundaries = _owned_descendants(shell, window["pid"], binaries[0], latest, proc_root)
    if (boundaries or own != set(identities) - {window["pid"]}
            or any(_process_identity(pid, proc_root) != identity for pid, identity in identities.items())):
        raise CommandError("Kitty process ownership changed before close")


def managed_close(shell: dict, window: dict, *, proc_root: Path = Path("/proc")) -> bool:
    """Authorize the special no-confirm launch, not an ordinary user's Kitty."""
    if not matches(window):
        return False
    pid = window.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    identity = graphical_stop.process(pid, proc_root)
    uid = os.getuid()
    if (identity is None or identity.uid != os.getuid()
            or not re.fullmatch(rf"/user\.slice/user-{uid}\.slice/user@{uid}\.service/app\.slice/"
                                r"wsctl-app-kitty-dashboard-[0-9a-f]{8}\.service", identity.group)):
        return False
    try:
        argv = (proc_root / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    if b"confirm_os_window_close=0" not in argv:
        return False
    environment = _launch_environment(pid)
    prefix = f"{WORKSPACE_LAUNCH_ENV}=".encode()
    tokens = [value[len(prefix):] for value in (environment or []) if value.startswith(prefix)]
    if (len(tokens) != 1 or not re.fullmatch(rb"[0-9a-f]{32}", tokens[0])
            or not workspace_launch_matches(pid, tokens[0].decode("ascii"))):
        return False
    require_safe_close(shell, window, proc_root=proc_root)
    if (graphical_stop.process(pid, proc_root) != identity
            or not workspace_launch_matches(pid, tokens[0].decode("ascii"))):
        raise CommandError("Managed Kitty process changed before close")
    return True


def capture(shell: dict, windows: dict[int, dict], *, proc_root: Path = Path("/proc")) -> tuple[dict, dict[int, str]]:
    """Capture only dashboard recipes; isolate ambiguity from another workspace."""
    for attempt in range(ATTEMPTS):
        record, errors = _capture_once(shell, windows, proc_root)
        if not errors or attempt == ATTEMPTS - 1:
            return record, errors
        time.sleep(RETRY_SECONDS)


SHELLS = ("bash", "zsh", "fish", "sh", "dash")


def _idle_terminal(shell: dict, window: dict, kitty: Path, children: dict[int, list[int]], proc_root: Path) -> bool:
    """Only idle shells run in this native Kitty window: an ordinary terminal.

    A busy pane could show a dashboard through tmux, so it stays unidentified.
    """
    pid = window.get("pid")
    if (type(pid) is not int or window.get("client_type") != "wayland" or window.get("sticky") is not False
            or not isinstance(shell.get("other_windows"), list)
            or sum(row.get("pid") == pid for row in [*shell["windows"], *shell["other_windows"]]) != 1
            or not _same_image(pid, kitty, proc_root)):
        return False
    own, _ = _owned_descendants(shell, pid, kitty, children, proc_root)
    shells = 0
    for child in own:
        identity = _process_identity(child, proc_root)
        if identity is None or identity.parent != pid or children.get(child):
            return False
        if any(_same_image(child, Path("/usr/bin") / name, proc_root) for name in SHELLS):
            shells += 1
        elif not (identity.tty_number == 0 and _same_image(child, kitty.with_name("kitten"), proc_root)):
            return False  # Kitty's own helpers have no terminal.
    return shells > 0


def ordinary_terminals(shell: dict, windows: dict[int, dict], *, proc_root: Path = Path("/proc")) -> frozenset[int]:
    """Kitty windows that are ordinary idle terminals: never saved, restored or closed."""
    targets = [window for window in windows.values() if matches(window)]
    if not targets:
        return frozenset()
    try:
        kitty = _binaries(_configuration())[0]
        children = _children_map(proc_root)
    except (OSError, RuntimeError, ValueError):
        return frozenset()  # They stay unidentified, as before.
    return frozenset(window["id"] for window in targets if _idle_terminal(shell, window, kitty, children, proc_root))


def _capture_once(shell: dict, windows: dict[int, dict], proc_root: Path) -> tuple[dict, dict[int, str]]:
    targets = [window for window in windows.values() if matches(window)]
    record = {"provider": "kitty-dashboard", "version": 1, "windows": []}
    errors = {}
    if not targets:
        return record, errors
    try:
        binaries = _binaries(_configuration())
        children = _children_map(proc_root)
    except (OSError, RuntimeError, ValueError) as error:
        return record, {window["id"]: str(error) for window in targets}
    observed = []
    for window in targets:
        if _idle_terminal(shell, window, binaries[0], children, proc_root):
            continue  # An ordinary terminal is neither a dashboard nor ambiguous.
        try:
            item, identities, boundaries = _observe_window(shell, window, binaries, children, proc_root)
            validate({**record, "windows": [item]})
            observed.append((window["pid"], item, identities, boundaries))
        except (OSError, RuntimeError, ValueError) as error:
            errors[window["id"]] = str(error)
    try:
        latest = _children_map(proc_root)
    except OSError:
        return record, {window["id"]: "Cannot recheck Kitty process ownership" for window in targets}
    for pid, item, identities, boundaries in observed:
        own, current_boundaries = _owned_descendants(shell, pid, binaries[0], latest, proc_root)
        if (current_boundaries != boundaries or own | current_boundaries != set(identities) - {pid}
                or any(_process_identity(child, proc_root) != identity for child, identity in identities.items())):
            errors[item["_native_id"]] = "Kitty process tree changed during capture"
        else:
            record["windows"].append(item)
    scopes = Counter((item["dashboard"]["profile"], item["dashboard"]["group"]) for item in record["windows"])
    for item in record["windows"]:
        if scopes[(item["dashboard"]["profile"], item["dashboard"]["group"])] > 1:
            errors[item["_native_id"]] = "Several Kitty windows expose the same dashboard scope"
    record["windows"] = [item for item in record["windows"] if item["_native_id"] not in errors]
    return record, errors


def validate(record: dict) -> None:
    if (not isinstance(record, dict) or record.keys() != {"provider", "version", "windows"}
            or record["provider"] != "kitty-dashboard" or type(record["version"]) is not int
            or record["version"] != 1 or not isinstance(record["windows"], list) or len(record["windows"]) > 128):
        raise ValueError("Invalid Kitty dashboard checkpoint")
    scopes = set()
    for item in record["windows"]:
        if not isinstance(item, dict) or item.keys() - {"dashboard", "placement", "_native_id", "_lifecycle_id"}:
            raise ValueError("Invalid Kitty dashboard recipe fields")
        agent_deck.validate_dashboard(item.get("dashboard"))
        if not item["dashboard"]["group"]:
            raise ValueError("Kitty dashboard requires a scoped Agent Deck group")
        scope = (item["dashboard"]["profile"], item["dashboard"]["group"])
        if scope in scopes:
            raise ValueError("Duplicate Kitty dashboard scope")
        scopes.add(scope)
        if "_native_id" in item and (type(item["_native_id"]) is not int or not item["_native_id"]):
            raise ValueError("Invalid Kitty native window identity")
        placement = item.get("placement")
        if (not isinstance(placement, dict) or placement.keys() - {*PLACEMENT_KEYS, "workspace_name"}
                or not isinstance(placement.get("workspace_name"), str)
                or not placement["workspace_name"] or type(placement.get("workspace")) is not int
                or placement["workspace"] < 0 or placement.get("state") not in {"normal", "maximized", "fullscreen", "minimized"}):
            raise ValueError("Invalid Kitty dashboard workspace placement")
        identity = placement.get("monitor_intent") or placement.get("monitor_identity")
        if not isinstance(identity, dict) or not any(identity.get(field) for field in ("edid_hash", "serial", "connector")):
            raise ValueError("Kitty dashboard has no physical monitor identity")
        for field in ("geometry", "geometry_relative"):
            geometry = placement.get(field)
            if (not isinstance(geometry, dict) or any(type(geometry.get(axis)) is not int for axis in ("x", "y", "width", "height"))
                    or min(geometry["width"], geometry["height"]) <= 0):
                raise ValueError("Invalid Kitty dashboard geometry")


def _verify_scope(binary: Path, recipe: dict) -> None:
    deadline = agent_deck._deadline(10.0)
    if recipe["profile"] not in agent_deck._profiles(binary, deadline):
        raise CommandError("Saved Agent Deck profile is missing")
    result = agent_deck._json(binary, ["-p", recipe["profile"], "group", "list", "--json"], deadline, "dashboard group inventory")
    remaining = [result.get("groups") if isinstance(result, dict) else None]
    count = 0
    while remaining:
        rows = remaining.pop()
        if not isinstance(rows, list):
            raise CommandError("Cannot verify the saved Agent Deck group")
        for group in rows:
            if not isinstance(group, dict) or not isinstance(group.get("path"), str):
                raise CommandError("Cannot verify the saved Agent Deck group")
            count += int(group["path"] == recipe["group"])
            if "children" in group:
                remaining.append(group["children"])
    if count != 1:
        raise CommandError("Saved Agent Deck group is missing or ambiguous")


def _launch_command(config: dict, binaries: tuple[Path, Path], recipe: dict) -> list[str]:
    kitty, deck = binaries
    caller = agent_deck._CALLER_ENV | {"KITTY_PID", "KITTY_WINDOW_ID", "AGENTDECK_PROFILE",
                                      "AGENTDECK_RESOLVED_GROUP", "AGENT_DECK_STOCK_BINARY"}
    command = ["/usr/bin/env", *[part for key in sorted(caller) for part in ("-u", key)],
               str(kitty), "--session", "none", "-o", "restore_session_after_logout=no",
               "-o", "confirm_os_window_close=0"]
    if directory := config.get("kitty_config_directory"):
        path = Path(directory) / "kitty.conf"
        if not path.is_file():
            raise CommandError("Configured Kitty dashboard configuration is missing")
        command.extend(["--config", str(path)])
    # The override prevents this launch from consuming the old native logout
    # snapshot. Explicit arguments launch a new dashboard, not a native task.
    command.extend(["--", str(deck), "-p", recipe["profile"], "-g", recipe["group"]])
    return command


def _problem_text(errors: dict[int, str]) -> str:
    return "; ".join(f"window {wid}: {detail}" for wid, detail in errors.items())


def _ensure_absent(shell: dict, recipe: dict) -> None:
    if not shell.get("available"):
        raise CommandError("Cannot verify whether the saved Kitty dashboard is already open")
    existing, errors = capture(shell, {window["id"]: window for window in shell["windows"]})
    if errors:
        raise CommandError("Cannot rule out an existing Kitty dashboard; no duplicate was launched "
                           f"({_problem_text(errors)})")
    if any(window["dashboard"] == recipe for window in existing["windows"]):
        raise CommandError("The saved Kitty dashboard is already open; no duplicate was launched")


def restore(item: dict, shell: dict, *, before_effect, timeout: float = 30) -> ProviderItemResult:
    try:
        validate({"provider": "kitty-dashboard", "version": 1, "windows": [item]})
        config = _configuration()
        binaries = _binaries(config)
        recipe = item["dashboard"]
        _ensure_absent(shell, recipe)
        _verify_scope(binaries[1], recipe)
        current = desktop.capture_shell(timeout=3)
        if current.get("enable_epoch") != shell.get("enable_epoch"):
            raise CommandError("GNOME changed before launching the Kitty dashboard")
        _ensure_absent(current, recipe)
        target = desktop.resolve_placement_target(item["placement"], provider="Kitty dashboard", shell=current)
        command = _launch_command(config, binaries, recipe)
    except (OSError, RuntimeError, ValueError) as error:
        raise ProviderEffectNotStarted(str(error)) from error
    token = uuid.uuid4().hex
    before_effect()
    launch_graphical_service(command, "kitty-dashboard", workspace_launch=token)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = desktop.capture_shell(timeout=min(3, max(.1, deadline - time.monotonic())))
        if not current.get("available") or current.get("enable_epoch") != shell.get("enable_epoch"):
            raise CommandError("GNOME changed while launching the Kitty dashboard")
        rows = [window for window in current["windows"] if matches(window)
                and workspace_launch_matches(window.get("pid"), token)]
        if len(rows) > 1:
            raise CommandError("Kitty launch produced ambiguous native windows")
        if rows:
            window = rows[0]
            captured, problems = capture(current, {window["id"]: window})
            if not problems and len(captured["windows"]) == 1:
                if captured["windows"][0]["dashboard"] != recipe:
                    raise CommandError("Kitty launch did not reopen the requested Agent Deck dashboard")
                before_effect()
                placed = desktop.move_window_result(window["id"], {**target, "stage_before_handoff": True},
                                                   timeout=min(10, max(.1, deadline - time.monotonic())))
                if not placement_accepted(placed):
                    raise CommandError("GNOME refused the Kitty dashboard placement")
                if placed.get("status") != "verified":
                    handoff = native_handoff_token(placed)
                    if not handoff or not desktop.wait_for_scoped_handoff(handoff, deadline):
                        raise CommandError("Kitty dashboard placement is not verified")
                final = desktop.capture_shell(timeout=min(3, max(.1, deadline - time.monotonic())))
                candidates = [row for row in final.get("windows", []) if row.get("id") == window["id"]
                              and row.get("pid") == window["pid"]]
                if (final.get("enable_epoch") != shell.get("enable_epoch") or len(candidates) != 1
                        or not placement_frame_matches(candidates[0], target)):
                    raise CommandError("The Kitty dashboard is not at its saved placement")
                verified, problems = capture(final, {row["id"]: row for row in final["windows"]})
                matches_recipe = [row for row in verified["windows"] if row["dashboard"] == recipe]
                if problems or len(matches_recipe) != 1 or matches_recipe[0]["_native_id"] != window["id"]:
                    raise CommandError("The Kitty dashboard content changed during placement"
                                       + (f" ({_problem_text(problems)})" if problems else ""))
                phase = PhaseEvidence(EvidenceState.VERIFIED)
                return ProviderItemResult("kitty-dashboard", item.get("_lifecycle_id", "dashboard"), phase, phase, phase,
                                          created=True, native_window_id=window["id"])
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    raise CommandError("Kitty dashboard did not acknowledge its exact launch before the deadline")
