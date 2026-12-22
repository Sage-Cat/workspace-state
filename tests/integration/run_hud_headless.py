#!/usr/bin/env python3
"""Opt-in native GNOME startup and workspace-lifecycle HUD tests.

The private Shell uses a disposable home, bus and display. The optional
lifecycle scenario submits only synthetic commands to a private wsctl fixture.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import re
import shutil
import hashlib
import signal
import subprocess
import sys
import tempfile
import time

from run_headless import stop

WINCTL_UUID = 'gnome-winctl-v3@sagecat.local'
HUD_UUID = 'login-hud-headless-test@sagecat.local'
REVISION = 'headless-hud-integration'
# Owns org.gnome.SessionManager on the private bus, as the real session manager
# does for the login HUD, and reports its unique name.
SESSION_MANAGER = '''
import sys
import gi
gi.require_version('Gio', '2.0')
from gi.repository import Gio, GLib
loop = GLib.MainLoop()
Gio.bus_own_name(Gio.BusType.SESSION, 'org.gnome.SessionManager', Gio.BusNameOwnerFlags.NONE, None,
                 lambda connection, name: print(connection.get_unique_name(), flush=True),
                 lambda connection, name: loop.quit())
loop.run()
'''


def inside(root: Path, output: Path, workspace_lifecycle: bool = False) -> int:
    if (Path(os.environ['XDG_RUNTIME_DIR']) != root / 'runtime'
            or Path.home() != root / 'home' or root.parent != Path('/tmp')
            or not root.name.startswith('wsctl-hud-headless-')
            or str(root / 'runtime') not in os.environ.get('DBUS_SESSION_BUS_ADDRESS', '')):
        raise RuntimeError('private home, runtime and bus are required')
    # Avoid reaching the host logind or user systemd when testing controls.
    os.environ['DBUS_SYSTEM_BUS_ADDRESS'] = os.environ['DBUS_SESSION_BUS_ADDRESS']
    results = []
    processes = []
    began = time.monotonic()

    def control(action='state', **values):
        reply = subprocess.run(['gdbus', 'call', '--session', '--dest', 'org.sagecat.GnomeWinCtl1',
                                '--object-path', '/org/sagecat/GnomeWinCtl1',
                                '--method', 'org.sagecat.GnomeWinCtl1.HudTestControl',
                                json.dumps({'action': action, **values})],
                               capture_output=True, text=True, timeout=2)
        if reply.returncode:
            raise RuntimeError(reply.stderr.strip())
        return json.loads(ast.literal_eval(reply.stdout)[0])

    def running_build():
        reply = subprocess.run(['gdbus', 'call', '--session', '--dest', 'org.sagecat.GnomeWinCtl1',
                                '--object-path', '/org/sagecat/LoginHud',
                                '--method', 'org.sagecat.LoginHud.GetState'],
                               capture_output=True, text=True, timeout=2, check=True)
        return json.loads(ast.literal_eval(reply.stdout)[0])['build']

    def until(predicate, timeout=6):
        deadline = min(began + (115 if workspace_lifecycle else 85), time.monotonic() + timeout)
        last = None
        while time.monotonic() < deadline:
            try:
                last = control()
                if predicate(last):
                    return last
            except RuntimeError as error:
                last = str(error)
            time.sleep(.08)
        raise RuntimeError(f'HUD condition timed out: {last}')

    def record(case, state, **extra):
        results.append({'case': case, 'passed': True, 'state': state, **extra})
        (output / 'results.json').write_text(json.dumps({'isolated': True, 'running': True, 'cases': results}, indent=2))

    def released(state):
        return state['modalCount'] == baseline and not state['reactive']

    try:
        manager = subprocess.Popen([sys.executable, '-c', SESSION_MANAGER], stdout=subprocess.PIPE, text=True)
        processes.append(manager)
        owner = manager.stdout.readline().strip()
        if not owner.startswith(':'):
            raise RuntimeError('the private session manager name was not acquired')
        # The HUD computes the same value from the name owner itself.
        session_id = hashlib.sha256(owner.encode()).hexdigest()[:16]
        with (output / 'gnome-shell.log').open('w') as log:
            shell = subprocess.Popen(['gnome-shell', '--headless', '--wayland', '--no-x11', '--sm-disable',
                                      '--wayland-display=wsctl-hud-integration', '--virtual-monitor=1280x720'],
                                     stdout=log, stderr=subprocess.STDOUT)
            processes.append(shell)
            until(lambda state: state['ready'], timeout=30)
            control('setup', sessionId=session_id, workspaceLifecycle=workspace_lifecycle)
            until(lambda state: not state['overviewVisible'] and state['modalCount'] == 0)
            control('setup', sessionId=session_id, workspaceLifecycle=workspace_lifecycle)  # Capture the baseline after overview animation releases its grab.
            initial = until(lambda state: state['baseline'] is not None)
            baseline = initial['baseline']
            assert isinstance(baseline, int), initial
            # The HUD resolved the session id from the bus; the fixture never sets it.
            until(lambda state: state['currentSessionId'] == session_id)
            assert initial['modalCount'] == baseline and not initial['visible'], initial
            build = running_build()
            assert build['uuid'] == HUD_UUID and build['revision'] == REVISION, build
            record('passive-enable-restores-no-modal-grab', initial, build=build)

            # The HUD compares status with the session id it resolved itself.
            control('publish', mode='startup', operation='5' * 32, state='running', statusSessionId='f' * 16)
            time.sleep(.5)
            other = control()
            assert other['operation'] is None and not other['visible'], other
            record('status-of-another-session-id-is-ignored', other)

            # A status document of a retired mode is never presented, and it
            # takes no modal grab or input from the session.
            control('publish', mode='shutdown', operation='7' * 32, state='running')
            time.sleep(.5)
            ignored = control()
            assert ignored['operation'] is None and not ignored['visible'] and not ignored['mapped'], ignored
            assert released(ignored) and not ignored['statusIndicatorVisible'], ignored
            record('shutdown-mode-status-is-ignored', ignored)

            # The GNOME unlock-dialog session mode is a session boundary: the
            # startup HUD must hide there, take no grab and never reserve input.
            control('publish', mode='startup', operation='e' * 32, state='running')
            shown = until(lambda state: state['operation'] == 'e' * 32 and state['visible'])
            assert released(shown), shown
            control('enter-lock-mode')
            locked = until(lambda state: state['sessionMode'] == 'unlock-dialog' and state['locked'] and
                           state['actorPresent'] and not state['visible'] and not state['statusIndicatorVisible'])
            assert released(locked), locked
            record('startup-hud-hides-at-the-lock-screen-without-a-grab', locked)
            control('leave-lock-mode')
            until(lambda state: state['sessionMode'] == 'user' and not state['locked'])

            # Disabling the extension while a Gio status load is in flight must
            # leave nothing behind; a re-enabled instance rejects the old epoch.
            disabled = control('disable-pending')
            assert released(disabled) and not disabled['actorPresent'], disabled
            record('disable-with-pending-gio-load-leaves-no-actor-or-grab', disabled)
            control('enable')
            enabled = until(lambda state: state['actorPresent'] and state['operation'] == 'e' * 32)
            time.sleep(.5)
            enabled = control()
            assert released(enabled) and enabled['currentEpochOwnsOld'] is False, enabled
            record('reenable-rejects-the-old-epoch-and-reloads-startup-status', enabled)
            # Exercise actual finite progress while mapped, resized and rebuilt.
            # Geometry observation itself must never allocate an unattached actor.
            publication = None
            for fraction, width in ((0, 1280), (.25, 1040), (.75, 1280), (1, 1100)):
                values = first_context(publication) if publication else {}
                publication = control('publish', mode='startup', operation='a' * 32, state='running', stages=[
                    {'id': 'workspace-save', 'label': 'Workspace progress', 'state': 'running', 'message': 'Synthetic finite progress', 'fraction': fraction},
                    {'id': 'fixture-progress', 'label': 'Second progress', 'state': 'running', 'message': 'Synthetic second progress', 'fraction': fraction},
                ], **values)
                until(lambda state: state['operation'] == 'a' * 32 and state['mapped'])
                control('layout', workArea={'x': 0, 'y': 0, 'width': width, 'height': 720})
                def correct_progress(state):
                    bars = [state.get('overallProgress'), *state.get('progressRows', [])]
                    return len(bars) == 3 and all(bar and bar['trackWidth'] > 0 and
                        abs(bar['fillWidth'] - bar['trackWidth'] * fraction) <= 2 and
                        (fraction == 0 or abs(bar['leftOffset']) <= 1) for bar in bars)
                progress = until(correct_progress)
            record('finite-progress-survives-native-resize-and-row-reconstruction', progress)
            startup = control('publish', mode='startup', operation='b' * 32, state='running')
            shown = until(lambda state: state['operation'] == 'b' * 32 and state['visible'])
            assert shown['statusIndicatorVisible'] and 'Abort restoration' in shown['actionLabels'], shown
            assert 'Run in background' in shown['actionLabels'], shown
            record('startup-accessible-actions-and-status-indicator', shown)
            control('publish', mode='shutdown', operation='7' * 32, state='running')
            time.sleep(.5)
            still = control()
            assert still['operation'] == 'b' * 32 and still['visible'] and still['titleText'] == shown['titleText'], still
            record('later-shutdown-mode-status-leaves-startup-presentation-unchanged', still)
            control('reopen-startup')
            focused = until(lambda state: state['focusLabel'] == 'Abort restoration')
            assert focused['focusGroupRegistered'], focused
            control('native-key', key='Tab')
            tabbed = until(lambda state: state['focusLabel'] == 'Run in background')
            record('native-tab-from-abort-reaches-background', tabbed)
            control('native-key', key='Return')
            hidden = until(lambda state: not state['visible'])
            assert hidden['dismissal']['reason'] == 'background' and not hidden['startupAbortPending'], hidden
            record('background-hides-hud-without-abort', hidden)
            control('publish', mode='startup', operation='b' * 32, state='running', **first_context(startup))
            time.sleep(.3)
            assert not control()['visible']
            control('reopen-startup')
            reopened = until(lambda state: state['visible'])
            assert not reopened['dismissal'], reopened
            record('panel-reopens-current-background-restoration', reopened)
            failed_write = control('startup-abort', failWrite=True)
            assert not failed_write['startupAbortPending'] and not failed_write['startupAbortReceipt'], failed_write
            record('abort-write-failure-keeps-restoration-running-and-action-retryable', failed_write)
            control('reopen-startup')
            until(lambda state: state['focusLabel'] == 'Abort restoration')
            control('native-key', key='Return')
            requested = until(lambda state: state['startupAbortPending'])
            record('native-return-activates-startup-abort', requested)
            repeated = control('startup-abort')
            assert requested['startupAbortReceipt'] == repeated['startupAbortReceipt'], repeated
            assert repeated['startupAbortPending'] and repeated['startupAbortReceipt']['operation_context'] == startup['context'], repeated
            record('repeated-abort-clicks-write-one-exact-context-receipt', repeated)
            control('publish', mode='startup', operation='b' * 32, state='degraded', cancelled=True,
                    operationState='cancelled', **first_context(startup))
            stopped = until(lambda state: state['titleText'] == 'Restoration stopped')
            assert not stopped['startupAbortPending'], stopped
            record('backend-cancelled-startup-is-stopped', stopped)

            if workspace_lifecycle:
                run_workspace_lifecycle(root, control, until, record)

            (output / 'final-hud.json').write_text(json.dumps(control(), indent=2))
    except Exception as error:
        results.append({'case': 'integration-error', 'passed': False, 'error': f'{type(error).__name__}: {error}'})
        return_code = 1
    else:
        return_code = 0
    finally:
        for process in reversed(processes):
            stop(process)
        log_path = output / 'gnome-shell.log'
        messages = log_path.read_text().splitlines() if log_path.exists() else []
        diagnostic_terms = ('needs an allocation', 'st_widget_get_theme_node',
                            'invalid (NULL) pointer instance', 'g_signal_connect_object: assertion', 'JS ERROR')
        diagnostics = {term: sum(term in line for line in messages) for term in diagnostic_terms}
        rendering_ok = not any(diagnostics.values())
        results.append({'case': 'hud-native-rendering-diagnostics', 'passed': rendering_ok,
                        'message_counts': diagnostics})
        if not rendering_ok:
            return_code = 1
        (output / 'results.json').write_text(json.dumps({'isolated': True, 'elapsed_seconds': time.monotonic() - began,
                                                        'cases': results}, indent=2))
    return return_code



def setup_workspace_fixture(root: Path) -> None:
    binary = root / 'home/.local/bin/wsctl'
    binary.parent.mkdir(parents=True, mode=0o700)
    shutil.copyfile(Path(__file__).with_name('hud_workspace_fixture.py'), binary)
    binary.chmod(0o700)

    def row(identifier, name, desired, **overrides):
        return {'id': identifier, 'name': name, 'desired': desired, 'observed': desired,
                'phase': 'idle', 'detail': '', 'windows': 0, 'runtime': [],
                'checkpoint': True, **overrides}

    state = {'version': 1, 'enabled': True, 'busy': False, 'compact_workspaces': True,
             'profile_progress': 1,
             'profiles': ['professional', 'gaming'],
             'profile_workspaces': {'professional': ['alpha'], 'gaming': ['bravo', 'charlie']},
             'current_profile': None,
             'workspaces': [row('alpha', 'Alpha', 'active', windows=1,
                               runtime=[{'id': 'worker', 'state': 'running', 'measured': {'populated': True}}]),
                            row('bravo', 'Bravo', 'background'),
                            row('charlie', 'Charlie', 'parked', observed='partial', phase='parking',
                                detail='Synthetic pending window')]}
    (root / 'runtime/lifecycle-state.json').write_text(json.dumps(state))
    (root / 'data/workspace-state/lifecycle').mkdir(parents=True, mode=0o700)


def run_workspace_lifecycle(root, control, until, record) -> None:
    runtime = root / 'runtime'
    ledger = runtime / 'lifecycle-requests.jsonl'

    def commands():
        return [json.loads(line) for line in ledger.read_text().splitlines()] if ledger.exists() else []

    def profile_requests(identifier):
        return [argv for argv in commands() if argv[:3] == ['lifecycle', 'profile', identifier]]

    def elapsed_seconds(state):
        match = re.search(r'≈(?:(\d+)m )?(\d+)s elapsed', state['workspaceManage']['progress'])
        return int(match.group(1) or 0) * 60 + int(match.group(2)) if match else -1

    def reported(state, *, open_=True):
        manage = state['workspaceManage']
        return (manage.get('open') is open_ and manage.get('mode') == 'lifecycle'
                and not manage.get('loading') and not manage.get('job') and len(manage.get('rows', [])) == 3)

    def selected(state, identifier, target):
        return any(choice['target'] == target and choice['selected']
                   for row in state['workspaceManage']['rows'] if row['id'] == identifier
                   for choice in row['choices'])

    def slider(state, identifier):
        return next(row['slider'] for row in state['workspaceManage']['rows'] if row['id'] == identifier)

    def at_stop(state, identifier, value, target):
        return (slider(state, identifier)['value'] == value and selected(state, identifier, target)
                and not slider(state, identifier)['dragging'])

    control('dismiss')
    until(lambda state: not state['visible'] and state['modalCount'] == 0)
    initial = until(lambda state: state['workspacePanelLabel'] == 'Profile unconfirmed')
    names = initial['workspaceNames']
    slots = initial['workspaceSlots']
    assert slots == 3 and names == ['Alpha', 'Bravo', 'Charlie'], initial
    control('workspace-overview')
    until(lambda state: state['overviewVisible'])
    control('workspace-manage')
    ready = until(lambda state: reported(state) and state['workspaceManage']['mapped']
                  and all(choice['mapped'] and choice['allocated']
                          for row in state['workspaceManage']['rows'] for choice in row['choices']))
    view = ready['workspaceManage']
    assert [row['id'] for row in view['rows']] == ['alpha', 'bravo', 'charlie'], view
    assert all([choice['label'] for choice in row['choices']] == ['Active', 'Background', 'Parked']
               for row in view['rows']), view
    assert all([label['label'] for label in row['labels']] == [row['name']]
               for row in view['rows']), view
    # The panel queries once at startup, after re-enable, and on opening Manage.
    # Record the bounded list-only baseline before testing local interactions.
    baseline_commands = commands()
    list_command = ['lifecycle', 'list', '--json']
    assert 1 <= len(baseline_commands) <= 4 and all(argv == list_command for argv in baseline_commands), baseline_commands
    assert not view['apply']['reactive'], view
    assert ready['workspacePanelLabel'] == 'Profile unconfirmed', ready
    overview_closed = until(lambda state: not state['overviewVisible'])
    record('native-manage-dismisses-overview-before-desktop-effects', overview_closed)
    record('native-lifecycle-manage-renders-names-and-three-states', ready)

    assert all(row['slider']['mapped'] and row['slider']['allocated'] and row['slider']['reactive']
               for row in view['rows']), view
    assert [row['slider']['value'] for row in view['rows']] == [0, .5, 1], view
    control('workspace-slider-pointer', id='alpha', phase='click', fraction=.48)
    until(lambda state: at_stop(state, 'alpha', .5, 'background') and state['workspaceManage']['apply']['reactive'])
    control('workspace-slider-pointer', id='alpha', phase='click', fraction=.08)
    until(lambda state: at_stop(state, 'alpha', 0, 'active') and not state['workspaceManage']['apply']['reactive'])
    control('workspace-slider-pointer', id='alpha', phase='begin', fraction=.08)
    until(lambda state: slider(state, 'alpha')['dragging'])
    control('workspace-slider-pointer', id='alpha', phase='move', fraction=.48)
    middle = until(lambda state: slider(state, 'alpha')['dragging'] and slider(state, 'alpha')['value'] == .5)
    assert selected(middle, 'alpha', 'active') and not middle['workspaceManage']['apply']['reactive'], middle
    control('workspace-slider-pointer', id='alpha', phase='move', fraction=.92)
    dragging = until(lambda state: slider(state, 'alpha')['dragging'] and slider(state, 'alpha')['value'] == 1)
    assert selected(dragging, 'alpha', 'active') and not dragging['workspaceManage']['apply']['reactive'], dragging
    control('workspace-slider-pointer', id='alpha', phase='end', fraction=.92)
    dragged = until(lambda state: at_stop(state, 'alpha', 1, 'parked') and state['workspaceManage']['apply']['reactive'])
    assert commands() == baseline_commands, dragged
    record('native-workspace-slider-pointer-snaps-and-stages-without-applying', dragged, drag_preview=dragging)

    for key, value, target in [('Home', 0, 'active'), ('Right', .5, 'background'), ('End', 1, 'parked'),
                               ('Left', .5, 'background'), ('Up', 1, 'parked'), ('Down', .5, 'background'),
                               ('Home', 0, 'active')]:
        control('workspace-slider-key', id='alpha', key=key)
        keyboard = until(lambda state: at_stop(state, 'alpha', value, target) and slider(state, 'alpha')['focused'])
        assert keyboard['workspaceManage']['apply']['reactive'] == (target != 'active'), keyboard
        assert target.capitalize() in slider(keyboard, 'alpha')['accessibleName'], keyboard
    control('workspace-slider-key', id='charlie', key='Space')
    retry = until(lambda state: state['workspaceManage']['apply']['reactive']
                  and 'retry queued' in slider(state, 'charlie')['accessibleName'])
    control('workspace-slider-key', id='charlie', key='Return')
    keyboard = until(lambda state: not state['workspaceManage']['apply']['reactive']
                     and 'retry queued' not in slider(state, 'charlie')['accessibleName'])
    assert commands() == baseline_commands, keyboard
    record('native-workspace-slider-keyboard-and-explicit-retry-stay-local', keyboard, pending_retry=retry)

    control('workspace-slider-accessible', id='alpha', value=.72)
    accessible = until(lambda state: at_stop(state, 'alpha', .5, 'background')
                       and state['workspaceManage']['apply']['reactive'])
    control('workspace-slider-accessible', id='alpha', value=.08)
    until(lambda state: at_stop(state, 'alpha', 0, 'active') and not state['workspaceManage']['apply']['reactive'])
    assert commands() == baseline_commands, accessible
    record('native-workspace-slider-accessible-value-snaps-without-applying', accessible)

    control('workspace-click', control='choice', id='alpha', target='background')
    chosen = until(lambda state: selected(state, 'alpha', 'background') and state['workspaceManage']['apply']['reactive'])
    assert commands() == baseline_commands, chosen
    def visible_members(state):
        return [label['label'] for label in state['workspaceManage']['profileMembers'] if label['mapped']]

    control('workspace-click', control='profile', id='professional')
    professional = until(lambda state: visible_members(state) == ['Alpha'])
    assert all(not label['mapped'] for row in professional['workspaceManage']['rows'] for label in row['labels']), professional
    control('workspace-click', control='profile', id='gaming')
    profile = until(lambda state: (state['workspaceManage']['apply']['reactive']
                    and any(item['id'] == 'gaming' and item['selected'] for item in state['workspaceManage']['profileControls'])
                    and all(not row['slider']['mapped'] for row in state['workspaceManage']['rows'])))
    assert all(not choice['reactive'] for row in profile['workspaceManage']['rows'] for choice in row['choices']), profile
    assert all(not row['slider']['visible'] and not row['slider']['reactive'] and not choice['mapped']
               for row in profile['workspaceManage']['rows'] for choice in row['choices']), profile
    assert all(not label['mapped'] for row in profile['workspaceManage']['rows'] for label in row['labels']), profile
    assert visible_members(profile) == ['Bravo', 'Charlie'], profile
    assert commands() == baseline_commands, profile
    record('native-workspace-profile-shows-only-ordered-member-names', profile, other_profile=professional)
    waiting_overview = control('workspace-apply-overview')
    assert waiting_overview['overviewVisible'] and waiting_overview['workspaceManage']['job'], waiting_overview
    assert 'Waiting for Overview to close' in waiting_overview['workspaceManage']['progress'], waiting_overview
    assert waiting_overview['profileSpawnOverviewVisible'] is None, waiting_overview
    busy = until(lambda state: state['workspaceManage']['job'] and profile_requests('gaming'))
    assert busy['workspaceManage']['progressMapped'] and 'Applying desktop profile gaming' in busy['workspaceManage']['progress'], busy
    assert busy['workspacePanelLabel'] == 'Updating profile…', busy
    assert not busy['workspaceManage']['apply']['reactive'], busy
    assert visible_members(busy) == ['Bravo', 'Charlie'] and not busy['overviewVisible'], busy
    assert busy['profileSpawnOverviewVisible'] is False, busy
    record('native-overview-animation-finishes-before-profile-subprocess', busy, waiting=waiting_overview)
    profile_command, = profile_requests('gaming')
    assert len(profile_command) == 5 and profile_command[3] == '--request-id', profile_command
    assert re.fullmatch(r'[a-f0-9]{32}', profile_command[4]), profile_command
    receipt = root / 'data/workspace-state/lifecycle/profile.json'
    saving = until(lambda state: 'Alpha: Saving application state' in state['workspaceManage']['progress']
                   and state['workspaceManage']['progressTrackMapped'])
    assert '0/3 processed' in saving['workspaceManage']['progress'], saving
    assert saving['workspaceManage']['progressFillScale'] == 0, saving
    assert json.loads(receipt.read_text())['progress']['request_id'] == profile_command[4]
    record('native-profile-correlates-checkpoint-progress-with-submitted-request', saving)
    (runtime / 'profile-next').touch()
    restoring = until(lambda state: 'Charlie: Restoring applications (1/3)' in state['workspaceManage']['progress']
                      and state['workspaceManage']['progressTrackMapped'])
    assert '1/3 processed · 1 verified · 0 blocked · 0 failed' in restoring['workspaceManage']['progress'], restoring
    assert abs(restoring['workspaceManage']['progressFillScale'] - 1/3) < .001, restoring
    before = receipt.read_bytes()
    base_elapsed = elapsed_seconds(restoring)
    assert base_elapsed >= 0, restoring
    aged = until(lambda state: elapsed_seconds(state) > base_elapsed
                 and 'Charlie: Restoring applications (1/3)' in state['workspaceManage']['progress'])
    assert receipt.read_bytes() == before and aged['workspaceManage']['job'], aged
    assert aged['workspaceManage']['progressFillScale'] == restoring['workspaceManage']['progressFillScale'], aged
    assert commands() == [*baseline_commands, profile_command], commands()
    record('native-profile-progress-updates-phase-subcount-and-elapsed-during-gated-command', aged, first_phase=restoring)
    assert not (runtime / 'profile-release').exists()
    start = time.monotonic()
    during = control()
    elapsed = time.monotonic() - start
    assert during['workspaceManage']['job'] and elapsed < 2, during
    record('native-shell-responds-during-gated-profile-subprocess', during, query_seconds=elapsed)
    (runtime / 'profile-release').touch()
    verifying = until(lambda state: state['workspaceManage']['open'] and state['workspaceManage']['loading']
                      and not state['workspaceManage']['job']
                      and commands().count(list_command) > len(baseline_commands))
    assert not (runtime / 'verification-release').exists() and not verifying['workspaceManage']['apply']['reactive'], verifying
    assert visible_members(verifying) == ['Bravo', 'Charlie'], verifying
    assert 'Checking the final desktop profile' in verifying['workspaceManage']['progress'], verifying
    assert verifying['workspaceManage']['progressTrackMapped'] and verifying['workspaceManage']['progressFillScale'] == 1, verifying
    assert 'progress' not in json.loads(receipt.read_text())
    (runtime / 'verification-release').touch()
    complete = until(lambda state: reported(state, open_=False) and state['workspaceSlots'] == slots
                     and commands().count(list_command) > len(baseline_commands))
    assert profile_requests('gaming') == [profile_command], commands()
    assert complete['workspacePanelLabel'] == 'Gaming', complete
    record('native-profile-completes-after-observed-state-verification', complete, awaited_list=verifying)

    control('workspace-manage')
    def current_profile(state, identifier):
        return any(item['id'] == identifier and item['current'] and item['selected']
                   for item in state['workspaceManage']['profileControls'])

    reopened = until(lambda state: reported(state) and state['workspacePanelLabel'] == 'Gaming' and current_profile(state, 'gaming')
                     and visible_members(state) == ['Bravo', 'Charlie'])
    assert not reopened['workspaceManage']['apply']['reactive'], reopened
    assert all(not row['slider']['mapped'] for row in reopened['workspaceManage']['rows']), reopened
    record('native-reopened-manage-selects-verified-current-profile', reopened)
    ledger_before_preview = commands()
    control('workspace-click', control='profile', id='professional')
    preview = until(lambda state: visible_members(state) == ['Alpha']
                    and state['workspaceManage']['apply']['reactive'])
    assert any(item['id'] == 'gaming' and item['current'] and not item['selected']
               for item in preview['workspaceManage']['profileControls']), preview
    assert any(item['id'] == 'professional' and not item['current'] and item['selected']
               for item in preview['workspaceManage']['profileControls']), preview
    assert commands() == ledger_before_preview, commands()
    control('workspace-click', control='close')
    until(lambda state: not state['workspaceManage']['open'] and state['modalCount'] == 0)
    control('workspace-manage')
    cancelled_preview = until(lambda state: reported(state) and current_profile(state, 'gaming')
                              and visible_members(state) == ['Bravo', 'Charlie'])
    assert not cancelled_preview['workspaceManage']['apply']['reactive'], cancelled_preview
    assert commands() == [*ledger_before_preview, ['lifecycle', 'list', '--json']], commands()
    record('native-profile-preview-cancel-keeps-current-selection', cancelled_preview, draft=preview)
    control('workspace-click', control='profile', id=None)
    custom = until(lambda state: reported(state) and selected(state, 'alpha', 'parked')
                   and all(row['slider']['mapped'] for row in state['workspaceManage']['rows']))
    assert not custom['workspaceManage']['apply']['reactive'], custom
    assert [label['label'] for label in custom['workspaceManage']['rows'][0]['labels']] == ['Alpha'], custom
    assert any(item['id'] == 'gaming' and item['current'] and not item['selected']
               for item in custom['workspaceManage']['profileControls']), custom
    record('native-custom-choice-shows-sliders-with-current-profile-still-indicated', custom)
    control('workspace-click', control='choice', id='alpha', target='active')
    until(lambda state: selected(state, 'alpha', 'active') and state['workspaceManage']['apply']['reactive'])
    control('workspace-click', control='apply')
    partial = until(lambda state: reported(state) and 'incomplete' in state['workspaceManage']['message'])
    assert [label['label'] for label in partial['workspaceManage']['rows'][0]['labels']] == ['Alpha'], partial
    assert commands().count(['lifecycle', 'set', 'alpha', 'active']) == 1, commands()
    assert not any(argv[0] == 'workspace' for argv in commands()), commands()
    record('native-partial-lifecycle-transition-retains-manage-without-legacy-fallback', partial)

    control('workspace-click', control='profile', id='professional')
    until(lambda state: visible_members(state) == ['Alpha'] and state['workspaceManage']['apply']['reactive'])
    control('workspace-click', control='apply')
    legacy_progress = until(lambda state: state['workspaceManage']['job'] and profile_requests('professional'))
    assert profile_requests('professional') == [['lifecycle', 'profile', 'professional']], commands()
    assert legacy_progress['workspaceManage']['progressMapped'] and not legacy_progress['workspaceManage']['progressTrackMapped'], legacy_progress
    assert 'Applying desktop profile professional' in legacy_progress['workspaceManage']['progress'], legacy_progress
    record('native-profile-without-progress-capability-uses-existing-cli-and-activity-label', legacy_progress)
    (runtime / 'professional-release').touch()
    failed_profile = until(lambda state: reported(state) and 'Synthetic profile failure' in state['workspaceManage']['message'])
    assert visible_members(failed_profile) == ['Alpha'], failed_profile
    assert not failed_profile['workspaceManage']['apply']['reactive'], failed_profile
    assert any(item['id'] == 'professional' and item['selected'] for item in failed_profile['workspaceManage']['profileControls']), failed_profile
    control('workspace-click', control='profile', id='professional')
    until(lambda state: state['workspaceManage']['apply']['reactive'])
    (runtime / 'lifecycle-mode').write_text('list-failure')
    control('workspace-click', control='apply')
    stale = until(lambda state: reported(state) and 'last known profile information' in state['workspaceManage']['message'])
    assert visible_members(stale) == ['Alpha'] and not stale['workspaceManage']['apply']['reactive'], stale
    assert all(not item['reactive'] for item in stale['workspaceManage']['profileControls']), stale
    control('workspace-click', control='close')
    until(lambda state: not state['workspaceManage']['open'] and state['modalCount'] == 0)
    (runtime / 'lifecycle-mode').unlink()
    control('workspace-manage')
    refreshed = until(lambda state: reported(state) and not visible_members(state)
                      and any(item['id'] is None and item['selected'] for item in state['workspaceManage']['profileControls']))
    assert not refreshed['workspaceManage']['apply']['reactive'], refreshed
    assert not any(item['current'] for item in refreshed['workspaceManage']['profileControls']), refreshed
    assert any(item['id'] == 'professional' and item['reactive'] and not item['selected']
               for item in refreshed['workspaceManage']['profileControls']), refreshed
    record('native-failed-profile-draft-abandoned-on-authoritative-reopen', refreshed, failed_refresh=stale)
    custom = until(lambda state: selected(state, 'alpha', 'active') and not visible_members(state)
                   and all(label['mapped'] for row in state['workspaceManage']['rows'] for label in row['labels']))
    record('native-profile-failure-retains-members-and-custom-reveals-all-workspaces', custom, failure=failed_profile)

    control('workspace-click', control='close')
    until(lambda state: not state['workspaceManage']['open'] and state['modalCount'] == 0)
    (runtime / 'lifecycle-mode').write_text('list-failure')
    control('workspace-manage')
    failed = until(lambda state: state['workspaceManage']['open'] and not state['workspaceManage']['loading']
                   and 'synthetic lifecycle report unavailable' in state['workspaceManage']['message'])
    assert not failed['workspaceManage']['apply']['reactive'] and not failed['workspaceManage']['rows'], failed
    assert not any(argv[0] == 'workspace' for argv in commands()), commands()
    assert failed['workspaceSlots'] == slots and failed['workspaceNames'] == names, failed
    record('native-failed-enabled-lifecycle-list-does-not-fallback', failed, commands=commands())
    control('workspace-click', control='close')
    until(lambda state: not state['workspaceManage']['open'] and state['modalCount'] == 0)
    (runtime / 'lifecycle-mode').unlink()
    control('workspace-manage')
    until(lambda state: reported(state) and slider(state, 'alpha')['mapped'])
    ledger_before_drag = commands()
    control('workspace-slider-pointer', id='alpha', phase='begin', fraction=.08)
    until(lambda state: slider(state, 'alpha')['dragging'])
    control('workspace-slider-pointer', id='alpha', phase='move', fraction=.92)
    until(lambda state: slider(state, 'alpha')['dragging'] and slider(state, 'alpha')['value'] == 1)
    cancelled = control('workspace-slider-close-during-drag')
    expected_cancel = {'dragging': False, 'grab': False, 'value': 0, 'touched': [], 'desired': 'active'}
    assert cancelled == expected_cancel, cancelled
    released_drag = control('workspace-slider-release-after-close')
    assert released_drag == expected_cancel, released_drag
    until(lambda state: not state['workspaceManage']['open'] and state['modalCount'] == 0)
    assert commands() == ledger_before_drag
    control('workspace-manage')
    reopened = until(lambda state: reported(state) and slider(state, 'alpha')['mapped']
                     and at_stop(state, 'alpha', 0, 'active'))
    assert not reopened['workspaceManage']['apply']['reactive']
    assert commands() == [*ledger_before_drag, ['lifecycle', 'list', '--json']]
    record('native-workspace-slider-close-cancels-drag-and-releases-grab', reopened)


def first_context(publication):
    return {key: publication[key] for key in ('context', 'startedAt')}



def source_evidence(source: Path, files: tuple[str, ...]) -> dict:
    hashes = {name: hashlib.sha256((source / name).read_bytes()).hexdigest() for name in files}
    # The contents are the authoritative input. A Git revision adds useful
    # provenance when the explicit checkout has repository metadata.
    revision = None
    if shutil.which('git'):
        result = subprocess.run(['git', '-C', str(source), 'rev-parse', 'HEAD'],
                                capture_output=True, text=True, timeout=3)
        if result.returncode == 0:
            revision = result.stdout.strip()
    return {'revision': revision, 'sha256': hashes}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--workspace-lifecycle', action='store_true', help='also exercise native Manage against a private synthetic wsctl')
    workspace = Path(__file__).resolve().parents[3]
    parser.add_argument('--winctl-source', type=Path, default=workspace / 'gnome-winctl')
    parser.add_argument('--hud-source', type=Path, default=workspace / 'login-hud')
    parser.add_argument('--inside', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.inside:
        return inside(args.inside, args.output, args.workspace_lifecycle)
    if not args.run:
        parser.error('--run is required; native integration is opt-in')
    for command in ('gnome-shell', 'dbus-run-session', 'gdbus', 'glib-compile-schemas'):
        if not shutil.which(command):
            raise RuntimeError(f'missing prerequisite: {command}')
    budget = 130 if args.workspace_lifecycle else 95
    outer_deadline = time.monotonic() + budget
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    output.chmod(0o700)
    (output / 'results.json').write_text(json.dumps({'isolated':True, 'running':True, 'cases':[]}))
    (output / 'final-hud.json').unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix='wsctl-hud-headless-', dir='/tmp') as temporary:
        root = Path(temporary)
        for name in ('home', 'tmp', 'runtime', 'config', 'data', 'cache', 'state', 'schemas'):
            (root / name).mkdir(mode=0o700)
        hud_files = ('extension.js', 'reports.js', 'hudView.js', 'stylesheet.css', 'metadata.json', 'buildInfo.js')
        evidence = {
            'winctl': source_evidence(args.winctl_source.resolve(), (f'extension/{WINCTL_UUID}/extension.js',)),
            'hud': source_evidence(args.hud_source.resolve(), hud_files),
            'workspace_lifecycle': args.workspace_lifecycle,
        }
        (output / 'source-evidence.json').write_text(json.dumps(evidence, indent=2))
        winctl = root / 'data/gnome-shell/extensions' / WINCTL_UUID
        shutil.copytree(args.winctl_source.resolve() / 'extension' / WINCTL_UUID, winctl)
        shutil.copyfile(Path(__file__).with_name('hud_fixture.js'), winctl / 'hudFixture.js')
        extension = winctl / 'extension.js'
        if hashlib.sha256(extension.read_bytes()).hexdigest() != evidence['winctl']['sha256'][f'extension/{WINCTL_UUID}/extension.js']:
            raise RuntimeError('WinCtl source changed during isolated staging')
        source = extension.read_text()
        assert source.count('<method name="GetCapabilities">') == 1
        assert source.count('    GetCapabilities() {') == 1
        source = "import {hudControl} from './hudFixture.js';\n" + source
        source = source.replace('<method name="GetCapabilities">', '<method name="HudTestControl"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>\n    <method name="GetCapabilities">')
        source = source.replace('    GetCapabilities() {', '    HudTestControl(value) { return hudControl.call(this, value); }\n\n    GetCapabilities() {')
        extension.write_text(source)
        hud = root / 'data/gnome-shell/extensions' / HUD_UUID
        hud.mkdir()
        for name in hud_files:
            shutil.copyfile(args.hud_source.resolve() / name, hud / name)
            if hashlib.sha256((hud / name).read_bytes()).hexdigest() != evidence['hud']['sha256'][name]:
                raise RuntimeError(f'HUD source changed during isolated staging: {name}')
        metadata = json.loads((hud / 'metadata.json').read_text())
        session_modes = metadata.get('session-modes')
        if session_modes != ['user', 'unlock-dialog']:
            raise RuntimeError(f'Login HUD must declare lock-screen session support, got {session_modes!r}')
        metadata.update(uuid=HUD_UUID, name='Disposable HUD integration fixture')
        (hud / 'metadata.json').write_text(json.dumps(metadata))
        for installed in (winctl, hud):
            (installed / 'buildInfo.js').write_text(f"export const BUILD_REVISION = '{REVISION}';\n")
        if args.workspace_lifecycle:
            setup_workspace_fixture(root)
        for schema in Path('/usr/share/glib-2.0/schemas').iterdir():
            if schema.name.endswith(('.xml', '.override')):
                (root / 'schemas' / schema.name).symlink_to(schema)
        (root / 'schemas/zz-wsctl-hud-integration.gschema.override').write_text(f'''[org.gnome.shell]
enabled-extensions=['{WINCTL_UUID}', '{HUD_UUID}']
disable-user-extensions=false
[org.gnome.mutter]
dynamic-workspaces=false
[org.gnome.desktop.wm.preferences]
num-workspaces={3 if args.workspace_lifecycle else 1}
workspace-names={['Alpha', 'Bravo', 'Charlie'] if args.workspace_lifecycle else ['Alpha']}
''')
        subprocess.run(['glib-compile-schemas', '--strict', str(root / 'schemas')], check=True, timeout=10)
        bus = root / 'session-bus.conf'
        bus.write_text(f'''<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN" "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><type>session</type><listen>unix:tmpdir={root / 'runtime'}</listen><auth>EXTERNAL</auth>
<policy context="default"><allow send_destination="*"/><allow receive_sender="*"/><allow own="*"/></policy></busconfig>''')
        env = dict(HOME=str(root / 'home'), PATH='/usr/bin:/bin', LANG='C.UTF-8',
                   TMPDIR=str(root / 'tmp'), TMUX_TMPDIR=str(root / 'tmp'),
                   XDG_RUNTIME_DIR=str(root / 'runtime'), XDG_CONFIG_HOME=str(root / 'config'),
                   XDG_DATA_HOME=str(root / 'data'), XDG_CACHE_HOME=str(root / 'cache'), XDG_STATE_HOME=str(root / 'state'),
                   XDG_CONFIG_DIRS=str(root / 'config'), XDG_DATA_DIRS='/usr/local/share:/usr/share',
                   WAYLAND_DISPLAY='wsctl-hud-integration', DISPLAY='', GDK_BACKEND='wayland',
                   GSETTINGS_BACKEND='memory', GSETTINGS_SCHEMA_DIR=str(root / 'schemas'),
                   GIO_USE_VFS='local', GVFS_DISABLE_FUSE='1', NO_AT_BRIDGE='1', GTK_A11Y='none',
                   IBUS_ADDRESS='unix:path=' + str(root / 'runtime/no-ibus'), GTK_IM_MODULE='gtk-im-context-simple',
                   LIBGL_ALWAYS_SOFTWARE='1', GALLIUM_DRIVER='llvmpipe', GNOME_SHELL_SESSION_MODE='gnome',
                   XDG_SESSION_TYPE='wayland', XDG_CURRENT_DESKTOP='GNOME')
        with (output / 'driver.log').open('w') as log:
            process = subprocess.Popen(['dbus-run-session', '--config-file', str(bus), '--', sys.executable,
                                        str(Path(__file__).resolve()), '--inside', str(root), '--output', str(output),
                                        *(['--workspace-lifecycle'] if args.workspace_lifecycle else [])],
                                       env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                return_code = process.wait(timeout=max(1, outer_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                return_code = 124
                (output / 'results.json').write_text(json.dumps({'isolated':True, 'cases':[
                    {'case':'outer-deadline', 'passed':False, 'error':f'private HUD integration exceeded {budget} seconds'}]}, indent=2))
            finally:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=2)
        return return_code


if __name__ == '__main__':
    raise SystemExit(main())
