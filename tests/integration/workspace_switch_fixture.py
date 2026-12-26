"""Native workspace off/on lifecycle, run by the private GNOME harness."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import subprocess
import time
import uuid


CALCULATOR = 'org.gnome.Calculator'
LAUNCHER = ['/usr/bin/gtk-launch', CALCULATOR]
SESSION_STATE = ['systemctl', '--user', 'show', '-p', 'ActiveState', '-p', 'Job', 'graphical-session.target']
WORKSPACES = ['Integration One', 'Integration Two', 'Integration Three']
TARGET = WORKSPACES[1]
APP = 'fixture-calculator'


def _require_private(root: Path) -> None:
    expected = {'HOME': root / 'home', 'TMUX_TMPDIR': root / 'tmp', 'XDG_RUNTIME_DIR': root / 'runtime',
                'XDG_CONFIG_HOME': root / 'config', 'XDG_DATA_HOME': root / 'data'}
    if (any(os.environ.get(key) != str(path) for key, path in expected.items())
            or str(root / 'runtime') not in os.environ.get('DBUS_SESSION_BUS_ADDRESS', '')
            or os.environ.get('DBUS_SYSTEM_BUS_ADDRESS') != os.environ.get('DBUS_SESSION_BUS_ADDRESS')
            or not (root / 'runtime/wsctl-integration').is_socket()):
        raise RuntimeError('workspace-switch fixture requires the live private GNOME session')


def _write_config(path: Path, text: str) -> None:
    """Write a configuration only its owner can change, whatever the umask.

    wsctl refuses a lifecycle configuration that others can write.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(text)


def _launch_calculator(run_command, root: Path, *, env=None):
    # gtk-launch may leave its output descriptors open in the application.
    # Use a file so waiting for the launcher does not wait for window closure.
    output = root / 'calculator.log'
    with output.open('a') as log:
        result = run_command(LAUNCHER, stdout=log, stderr=subprocess.STDOUT, timeout=5, env=env)
    return subprocess.CompletedProcess(LAUNCHER, result.returncode, '', output.read_text() if result.returncode else '')


def bridge_systemd() -> None:
    """Adapt the graphical-service launch and session readiness in the private bus."""
    root = Path(os.environ['XDG_RUNTIME_DIR']).parent
    _require_private(root)
    run_command = subprocess.run

    def run(arguments, *args, **kwargs):
        if arguments == SESSION_STATE:
            # Corroborate that GNOME is currently serving the fixture bus before
            # translating its readiness to the systemd properties wsctl expects.
            native = run_command(['gnome-winctl', 'status', '--json'], capture_output=True, text=True, timeout=3)
            state = json.loads(native.stdout) if native.returncode == 0 else {}
            if state.get('build', {}).get('revision') == 'headless-integration' and state.get('available') is True:
                (root / 'session-active').touch()
                return subprocess.CompletedProcess(arguments, 0, 'ActiveState=active\nJob=\n', '')
            return subprocess.CompletedProcess(arguments, 1, '', 'private GNOME is unavailable')
        if (arguments[:-1] == ['/usr/bin/systemctl', '--user', 'show', '-p', 'LoadState', '-p', 'ActiveState',
                              '-p', 'UnitFileState', '-p', 'Job']):
            # This isolated bus deliberately has no real user manager or
            # competing autostart units. Actual systemd ownership is tested
            # independently with disposable units.
            return subprocess.CompletedProcess(arguments, 0, 'LoadState=not-found\nActiveState=inactive\nUnitFileState=\nJob=\n', '')
        if arguments == ['/usr/bin/gnome-extensions', 'list', '--enabled']:
            # The fixture injected only its own WinCtl extension in a private
            # Shell; there is no AWSM or ordinary desktop extension in it.
            native = run_command(['gnome-winctl', 'status', '--json'], capture_output=True, text=True, timeout=3)
            if native.returncode == 0 and json.loads(native.stdout).get('build', {}).get('revision') == 'headless-integration':
                return subprocess.CompletedProcess(arguments, 0, 'gnome-winctl-v3@sagecat.local\n', '')
            return subprocess.CompletedProcess(arguments, 1, '', 'private GNOME extension unavailable')
        if arguments[:1] == ['/usr/bin/systemd-run']:
            split = arguments.index('--') if '--' in arguments else len(arguments)
            cmd = arguments[split + 1:]
            # wsctl finds the new window by the launch receipt in its process
            # environment, for terminals and applications alike.
            env = os.environ.copy()
            for arg in arguments[:split]:
                if arg.startswith('--setenv='):
                    match = re.fullmatch(r'--setenv=WSCTL_WORKSPACE_LAUNCH=([0-9a-f]{32})', arg)
                    if not match:
                        raise RuntimeError('unexpected fixture service environment')
                    env['WSCTL_WORKSPACE_LAUNCH'] = match[1]
            if (cmd[:2] == ['/usr/bin/alacritty', '--title'] and
                    cmd[3:] == ['-o', 'window.dynamic_title=true', '-e', 'tmux',
                                'attach-session', '-t', '=integration:']):
                with (root / 'terminal.log').open('a') as log:
                    subprocess.Popen(cmd, stdout=log, stderr=log, env=env)
                return subprocess.CompletedProcess(arguments, 0, '', '')
            if cmd != LAUNCHER:
                raise RuntimeError('fixture cannot start other graphical services')
            with (root / 'launches').open('a') as log:
                log.write(CALCULATOR + '\n')
            return _launch_calculator(run_command, root, env=env)
        return run_command(arguments, *args, **kwargs)

    subprocess.run = run
    # In the disposable fixture only, crash a distinct wsctl worker after an
    # observed native effect but before it can write the verified receipt.
    if os.environ.get('WSCTL_FIXTURE_INTERRUPT') == 'close':
        from workspace_state import desktop
        original_close = desktop.close_window

        def interrupt_close(*args, **kwargs):
            original_close(*args, **kwargs)
            os._exit(77)
        desktop.close_window = interrupt_close
    elif os.environ.get('WSCTL_FIXTURE_INTERRUPT') == 'restore':
        from workspace_state import lifecycle_session
        original_restore = lifecycle_session._restore_item

        def interrupt_restore(*args, **kwargs):
            original_restore(*args, **kwargs)
            os._exit(78)
        lifecycle_session._restore_item = interrupt_restore

    if expected_pin := os.environ.get('WSCTL_FIXTURE_EXPECT_PIN'):
        from workspace_state import desktop
        original_remove = desktop.remove_workspace

        def verify_pin_before_remove(index, name, epoch):
            if name == TARGET:
                directory = root / 'data/workspace-state/lifecycle/two'
                state = json.loads((directory / 'state.json').read_text())
                assert state['desired'] == state['observed'] == 'parked' and state['phase'] == 'idle', state
                assert expected_pin in state['recovery_checkpoints'], state
                assert (directory / 'checkpoints' / f'{expected_pin}.json').is_file()
                assert state['checkpoint'] != expected_pin
                (root / 'pin-before-remove').write_text(expected_pin)
            return original_remove(index, name, epoch)
        desktop.remove_workspace = verify_pin_before_remove


def run(root: Path, output: Path, wsctl_source: Path, results: list[dict]) -> None:
    _require_private(root)
    config = root / 'config/workspace-state'
    config.mkdir()
    (config / 'desktop-apps.toml').write_text(f'''[[apps]]
id = "{APP}"
label = "Fixture Calculator"
aliases = ["{CALCULATOR}", "gnome-calculator"]
desktop_ids = ["{CALCULATOR}"]
executables = ["workspace-switch-fixture-calculator"]
''')
    desktop_files = root / 'data/applications'
    desktop_files.mkdir()
    (desktop_files / f'{CALCULATOR}.desktop').write_text('''[Desktop Entry]
Type=Application
Name=Fixture Calculator
Exec=/usr/bin/gnome-calculator
DBusActivatable=false
''')
    python_hook = root / 'python'
    python_hook.mkdir()
    (python_hook / 'sitecustomize.py').write_text(
        'from workspace_switch_fixture import bridge_systemd\nbridge_systemd()\n')
    wsctl_env = dict(os.environ, PYTHONPATH=f'{python_hook}:{Path(__file__).parent}')
    generation = root / 'runtime/workspace-state/login-generation'
    generation.parent.mkdir(exist_ok=True)
    generation.write_text(uuid.uuid4().hex[:16] + '\n')
    # A distinct key: merging the two identifiers would change a directory or a scope.
    generation.with_name('login-key').write_text(uuid.uuid4().hex[:16] + '\n')

    def record(case, **detail):
        results.append({'case': case, 'passed': True, **detail})

    def command(arguments, *, env=None, code=0, timeout=12):
        process = subprocess.run(arguments, env=env, capture_output=True, text=True, timeout=timeout)
        with (output / 'workspace-commands.log').open('a') as log:
            log.write(f'{arguments}\n{process.stdout}{process.stderr}\n')
        if process.returncode != code:
            raise RuntimeError(f'{arguments} exited {process.returncode}: {process.stdout}{process.stderr}')
        return process.stdout

    def wsctl(*arguments, timeout=20, startup_context=None, code=0, interrupt=None, expected_pin=None):
        env = wsctl_env if startup_context is None else {**wsctl_env, 'WSCTL_OPERATION_CONTEXT': startup_context}
        if interrupt is not None:
            env = {**env, 'WSCTL_FIXTURE_INTERRUPT': interrupt}
        if expected_pin is not None:
            env = {**env, 'WSCTL_FIXTURE_EXPECT_PIN': expected_pin}
        return command([str(wsctl_source / 'bin/wsctl'), *arguments], env=env, timeout=timeout, code=code)

    def winctl(*arguments, code=0):
        return json.loads(command(['gnome-winctl', *arguments, '--json'], code=code))

    def window(selected):
        found = [item for item in winctl('state')['windows'] if selected(item)]
        assert len(found) <= 1, found
        return found[0] if found else None

    def calculator():
        return window(lambda item: CALCULATOR.lower() in item['app_ids'])

    def neighbor():
        return window(lambda item: item['title'] == 'Workspace integration fixture')

    def live_projection(item):
        return {key: item[key] for key in ('id', 'pid', 'workspace', 'monitor', 'state', 'geometry')}

    def report(target_state):
        rows = json.loads(wsctl('workspace', 'list', '--json'))['workspaces']
        assert [item['name'] for item in rows] == WORKSPACES, rows
        assert [item['state'] for item in rows] == ['on', target_state, 'on'], rows

    def wait_for_window(get_window):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if result := get_window():
                return result
            time.sleep(.1)
        raise RuntimeError('fixture application window did not appear')

    tmux_socket = root / 'tmp' / f'tmux-{os.getuid()}/default'
    deadline = time.monotonic() + 5
    while not tmux_socket.is_socket() and time.monotonic() < deadline:
        time.sleep(.1)
    assert tmux_socket.is_socket(), 'the private tmux server did not start'
    command(['tmux', 'new-session', '-d', '-s', 'integration', 'sleep 180'])
    tmux_session = command(['tmux', 'list-sessions', '-F', '#{session_id} #{session_name}'])

    launch = _launch_calculator(subprocess.run, root)
    if launch.returncode:
        raise RuntimeError(f'fixture calculator launcher failed: {launch.stderr}')
    initial = wait_for_window(calculator)
    untouched = live_projection(wait_for_window(neighbor))
    assert untouched['workspace'] == 0, untouched
    for index in (0, 1):
        result = winctl('place', str(initial['id']), '--target-json', json.dumps({
            'workspace': index, 'monitor': 1, 'state': 'maximized', 'stage_before_handoff': True,
        }), '--wait', '--timeout', '9')
        assert result['status'] == 'verified', result
    original = live_projection(calculator())
    assert original['workspace'] == 1 and original['monitor'] == 1, original
    report('on')
    # Chrome is deliberately absent from the fixture. Verify the target's
    # successful capture separately from other desktop provider coverage.
    wsctl('save', '--allow-partial')
    checkpoint = json.loads(wsctl('show', '--json'))
    assert checkpoint['category_provenance']['social-apps']['state'] == 'captured'
    saved = checkpoint['social_apps'][APP]['windows']
    assert len(saved) == 1 and saved[0]['workspace_name'] == TARGET and saved[0]['monitor'] == 1, saved
    record('workspace-switch-saves-native-configured-app', original=original, neighboring_window=untouched)

    epoch = winctl('state')['enable_epoch']
    close = ['close', str(original['id']), '--workspace', '1', '--pid', str(original['pid'])]
    assert winctl(*close, '--epoch', 'stale-fixture-epoch', code=1)['reason'] == 'stale_epoch'
    assert winctl(*close, '--epoch', epoch, '--workspace-name', 'Renamed Fixture', code=1)['reason'] == 'workspace_name_changed'
    assert live_projection(calculator()) == original
    record('workspace-switch-native-refuses-stale-epoch-and-mismatched-name')

    wsctl('workspace', 'off', '--', TARGET)
    report('off')
    assert calculator() is None and live_projection(neighbor()) == untouched
    # The directory also keeps the canonical workspace order next to the archives.
    [archive] = [path for path in (root / 'data/workspace-state/workspaces').glob('*.json')
                 if path.name != 'workspace-order.json']
    assert archive.stat().st_mode & 0o777 == 0o600
    assert archive.parent.stat().st_mode & 0o777 == 0o700
    preserved = archive.read_bytes()
    parked = json.loads(preserved)
    assert parked['phase'] == 'off' and parked['snapshot']['social_apps'][APP]['windows'][0]['_native_id'] == original['id'], parked
    assert json.loads(wsctl('show', '--json'))['social_apps'][APP]['windows'] == saved
    assert winctl(*close, '--epoch', epoch)['status'] == 'absent'
    record('workspace-switch-off-closes-exact-window-and-archives-recipe')

    # New worker generation equivalent to the login identity inputs. It
    # starts with no category marker while the ordinary checkpoint still
    # contains the recipe for the now absent calculator window.
    startup_generation = uuid.uuid4().hex
    generation.write_text(startup_generation + '\n')
    initializer = '''
import json
import sys
from workspace_state.login_status import initialize
from workspace_state.operations import current

if not initialize(sys.argv[1], show_startup_hud=False):
    raise SystemExit('could not initialize the private startup owner')
print(json.dumps(current().to_dict()))
'''
    startup_context = command(['python3', '-c', initializer, startup_generation],
                              env=dict(os.environ, PYTHONPATH=str(wsctl_source / 'src'))).strip()
    startup = wsctl('startup', 'social-apps', '--wait', '8', timeout=20, startup_context=startup_context)
    assert 'Startup has no saved social-apps items.' in startup, startup
    assert not (root / 'launches').exists() and calculator() is None
    report('off')
    record('workspace-switch-new-startup-process-suppresses-archived-slot')

    autosave = wsctl('save', '--auto')
    assert 'checkpoint saved to' in autosave and (root / 'session-active').exists(), autosave
    periodic = json.loads(wsctl('show', '--json'))
    assert periodic['category_provenance']['social-apps']['source'] == 'auto-save'
    assert archive.read_bytes() == preserved and calculator() is None
    wsctl('workspace', 'off', '--', TARGET)
    assert archive.read_bytes() == preserved
    record('workspace-switch-auto-checkpoint-preserves-independent-archive')

    wsctl('workspace', 'on', '--', TARGET, timeout=45)
    report('on')
    restored = live_projection(calculator())
    assert restored['id'] != original['id'], restored
    assert all(restored[key] == original[key] for key in ('workspace', 'monitor', 'state')), (original, restored)
    assert all(abs(restored['geometry'][key] - original['geometry'][key]) <= 3
               for key in original['geometry']), (original, restored)
    assert live_projection(neighbor()) == untouched and winctl('state')['active_workspace'] == 0
    assert command(['tmux', 'list-sessions', '-F', '#{session_id} #{session_name}']) == tmux_session
    assert (root / 'launches').read_text().splitlines() == [CALCULATOR]
    assert json.loads(archive.read_text())['phase'] == 'on'
    resumed = json.loads(wsctl('show', '--json'))['social_apps'][APP]['windows']
    assert len(resumed) == 1 and resumed[0]['workspace_name'] == TARGET and resumed[0]['monitor'] == 1, resumed
    wsctl('workspace', 'on', '--', TARGET)
    assert live_projection(calculator()) == restored and (root / 'launches').read_text().splitlines() == [CALCULATOR]
    record('workspace-switch-on-restores-native-placement-without-touching-neighbor', restored=restored)


    def terminal():
        return window(lambda item: 'alacritty' in item['app_ids'])

    # Detach an actual terminal and prove the same pane process survives.
    with (root / 'terminal.log').open('a') as log:
        subprocess.Popen(['/usr/bin/alacritty', '--title', 'Fixture terminal',
                          '-o', 'window.dynamic_title=false', '-e', 'tmux',
                          'attach-session', '-t', '=integration:'], stdout=log, stderr=log)
    client = wait_for_window(terminal)
    for slot in (0, 2):
        target = {'workspace': slot, 'monitor': 1, 'state': 'maximized', 'stage_before_handoff': True}
        assert winctl('place', str(client['id']), '--target-json', json.dumps(target),
                      '--wait', '--timeout', '9')['status'] == 'verified'
    before = live_projection(terminal())
    panes = ['tmux', 'list-panes', '-t', '=integration:', '-F', '#{pane_id} #{pane_pid}']
    process_identity = command(panes)
    wsctl('workspace', 'off', '--', WORKSPACES[2])
    assert terminal() is None and command(panes) == process_identity
    wsctl('workspace', 'on', '--', WORKSPACES[2], timeout=45)
    after = live_projection(terminal())
    assert after['id'] != before['id'] and command(panes) == process_identity
    assert all(before[key] == after[key] for key in ('workspace', 'monitor', 'geometry', 'state'))
    wsctl('workspace', 'on', '--', WORKSPACES[2])
    assert live_projection(terminal()) == after and live_projection(calculator()) == restored
    assert live_projection(neighbor()) == untouched
    record('workspace-switch-terminal-reattaches-the-original-tmux-pane', original=before, restored=after)

    # Exercise the new independent lifecycle in the same private session.
    # Only the stateless Calculator is explicitly approved for automatic close.
    # The neighboring unsupported fixture and live tmux task remain untouched.
    lifecycle_config = config / 'lifecycle.toml'
    policy = f'''version=1
enabled=false
[workspaces.one]
name="{WORKSPACES[0]}"
[workspaces.two]
name="{WORKSPACES[1]}"
close_safe_apps=["{APP}"]
[workspaces.three]
name="{WORKSPACES[2]}"
[profiles.focus]
one="active"
two="parked"
three="background"
'''
    _write_config(lifecycle_config, policy)
    initialized = json.loads(wsctl('lifecycle', 'checkpoint', '--initialize', '--workspace', 'two'))
    assert initialized['two']['state'] == 'verified', initialized
    _write_config(lifecycle_config, policy.replace('enabled=false', 'enabled=true'))
    names = [item['name'] for item in winctl('state')['workspaces']]
    original = live_projection(calculator())
    counts = (root / 'launches').read_text().splitlines()
    parked = json.loads(wsctl('lifecycle', 'set', 'two', 'parked'))
    assert parked['observed'] == 'parked' and calculator() is None, parked
    assert [item['name'] for item in winctl('state')['workspaces']] == names
    assert live_projection(neighbor()) == untouched and live_projection(terminal()) == after
    assert command(panes) == process_identity
    state_file = root / 'data/workspace-state/lifecycle/two/state.json'
    checkpoint = json.loads(state_file.read_text())['checkpoint']
    wsctl('lifecycle', 'set', 'two', 'parked')
    autosave = json.loads(wsctl('lifecycle', 'checkpoint', '--auto', '--workspace', 'two'))
    assert autosave['two']['state'] == 'skipped'
    login = json.loads(wsctl('lifecycle', 'login', code=3))
    assert login['two']['state'] == 'skipped' and calculator() is None, login
    assert json.loads(state_file.read_text())['checkpoint'] == checkpoint
    assert (root / 'launches').read_text().splitlines() == counts
    record('lifecycle-permanent-slot-park-fenced-checkpoint-and-login')
    activated = json.loads(wsctl('lifecycle', 'set', 'two', 'active', timeout=60))
    assert activated['observed'] == 'active', activated
    live = live_projection(calculator())
    assert live['id'] != original['id'] and live['workspace'] == original['workspace']
    assert live['monitor'] == original['monitor'] and live['state'] == original['state']
    wsctl('lifecycle', 'set', 'two', 'background')
    wsctl('lifecycle', 'set', 'two', 'active')
    assert live_projection(calculator()) == live and live_projection(neighbor()) == untouched
    assert live_projection(terminal()) == after and command(panes) == process_identity
    assert [item['name'] for item in winctl('state')['workspaces']] == names
    assert (root / 'launches').read_text().splitlines() == counts + [CALCULATOR]
    record('lifecycle-activation-and-background-verified-native-placement-and-no-duplicate')

    # A normal capture after restore recognizes the new native occurrence,
    # and a second park does not require accepting deliberate-close loss.
    capture = json.loads(wsctl('lifecycle', 'checkpoint', '--workspace', 'two'))
    assert capture['two']['state'] == 'verified', capture
    verified = json.loads(state_file.read_text())['checkpoint']
    wsctl('lifecycle', 'set', 'two', 'parked', interrupt='close', code=77)
    deadline = time.monotonic() + 8
    while calculator() is not None and time.monotonic() < deadline:
        time.sleep(.1)
    assert calculator() is None
    interrupted = json.loads(state_file.read_text())
    assert interrupted['desired'] == 'parked' and interrupted['phase'] == 'parking'
    assert interrupted['checkpoint'] and any(item['state'] == 'requested' for item in interrupted['receipts'].values())
    assert (root / 'data/workspace-state/lifecycle/two/checkpoints' / (verified + '.json')).is_file()
    login = json.loads(wsctl('lifecycle', 'login', code=3))
    assert login['two']['state'] == 'skipped' and calculator() is None
    wsctl('lifecycle', 'set', 'two', 'parked')
    assert json.loads(state_file.read_text())['observed'] == 'parked'
    record('lifecycle-repeat-checkpoint-and-process-interruption-after-native-close')

    wsctl('lifecycle', 'set', 'two', 'active', interrupt='restore', code=78, timeout=60)
    opened = live_projection(wait_for_window(calculator))
    partial = json.loads(state_file.read_text())
    assert partial['phase'] == 'opening' and partial['desired'] == 'active'
    assert any(item['state'] == 'requested' for item in partial['receipts'].values())
    launched = (root / 'launches').read_text().splitlines()
    wsctl('lifecycle', 'set', 'two', 'active', timeout=60)
    assert live_projection(calculator()) == opened
    assert (root / 'launches').read_text().splitlines() == launched
    assert live_projection(neighbor()) == untouched and live_projection(terminal()) == after
    assert [item['name'] for item in winctl('state')['workspaces']] == names
    record('lifecycle-process-interruption-after-restore-reconciles-without-duplicate')

    # Compact mode keeps the logical ID and recipe, but removes its native
    # GNOME workspace. The terminal on the following slot must retain its
    # window and pane identities while only its physical index changes.
    _write_config(lifecycle_config, policy.replace('enabled=false', 'enabled=true\ncompact_workspaces=true'))
    counts = (root / 'launches').read_text().splitlines()
    parked = json.loads(wsctl('lifecycle', 'set', 'two', 'parked'))
    assert parked['observed'] == 'parked' and calculator() is None, parked
    compact_names = [item['name'] for item in winctl('state')['workspaces']]
    assert compact_names == [names[0], names[2]], compact_names
    assert live_projection(neighbor()) == untouched
    assert live_projection(terminal()) == {**after, 'workspace': 1}
    assert command(panes) == process_identity
    row = next(item for item in json.loads(wsctl('lifecycle', 'list', '--json'))['workspaces'] if item['id'] == 'two')
    assert row['desired'] == row['observed'] == 'parked' and row['windows'] == 0 and row['checkpoint'], row
    checkpoint = json.loads(state_file.read_text())['checkpoint']
    autosave = json.loads(wsctl('lifecycle', 'checkpoint', '--auto', '--workspace', 'two'))
    assert autosave['two']['state'] == 'skipped', autosave
    login = json.loads(wsctl('lifecycle', 'login', code=3))
    assert login['two']['state'] == 'skipped' and calculator() is None, login
    assert json.loads(state_file.read_text())['checkpoint'] == checkpoint
    assert [item['name'] for item in winctl('state')['workspaces']] == compact_names
    assert (root / 'launches').read_text().splitlines() == counts
    activated = json.loads(wsctl('lifecycle', 'set', 'two', 'active', timeout=60))
    assert activated['observed'] == 'active', activated
    compact_restored = live_projection(calculator())
    assert compact_restored['id'] != opened['id']
    assert all(compact_restored[key] == opened[key] for key in ('workspace', 'monitor', 'state'))
    assert [item['name'] for item in winctl('state')['workspaces']] == names
    wsctl('lifecycle', 'set', 'two', 'active')
    assert live_projection(calculator()) == compact_restored
    assert live_projection(neighbor()) == untouched and live_projection(terminal()) == after
    assert command(panes) == process_identity
    assert (root / 'launches').read_text().splitlines() == counts + [CALCULATOR]
    record('lifecycle-compact-slot-park-and-reactivate', parked_names=compact_names, restored_names=names,
           restored=compact_restored, neighboring_windows_preserved=True, parked_fence_verified=True,
           duplicate_retry_avoided=True)

    # A window closed in a common active workspace is saved as closed, so a
    # profile switch never resurrects it; the prior recipe stays in history.
    _write_config(lifecycle_config, lifecycle_config.read_text() + '''[profiles.retain]
one="active"
two="active"
three="background"
''')
    capture = json.loads(wsctl('lifecycle', 'checkpoint', '--workspace', 'two'))
    assert capture['two']['state'] == 'verified', capture
    previous = json.loads(state_file.read_text())['checkpoint']
    old_checkpoint = state_file.parent / 'checkpoints' / f'{previous}.json'
    old_bytes = old_checkpoint.read_bytes()
    counts = (root / 'launches').read_text().splitlines()
    assert winctl('close', str(compact_restored['id']), '--workspace', '1',
                  '--pid', str(compact_restored['pid']), '--epoch', winctl('state')['enable_epoch'],
                  '--workspace-name', TARGET)['status'] == 'requested'
    deadline = time.monotonic() + 8
    while calculator() is not None and time.monotonic() < deadline:
        time.sleep(.1)
    assert calculator() is None
    autosave = json.loads(wsctl('lifecycle', 'checkpoint', '--auto', '--workspace', 'two'))
    assert autosave['two']['state'] == 'verified', autosave
    retained_state = json.loads(state_file.read_text())
    closed_checkpoint = retained_state['checkpoint']
    assert closed_checkpoint != previous and retained_state['observed'] == 'active'
    assert not retained_state['checkpoint_attention'] and old_checkpoint.read_bytes() == old_bytes
    # The other two scopes are intentionally uninitialized. Retaining the
    # sole verified active scope succeeds, but parking it would leave no
    # verified incoming workspace to replace it.
    retain = json.loads(wsctl('lifecycle', 'profile', 'retain', code=3))
    assert retain['two']['state'] == 'verified' and retain['two']['desired'] == 'active', retain
    row = next(item for item in json.loads(wsctl('lifecycle', 'list', '--json'))['workspaces'] if item['id'] == 'two')
    assert row['desired'] == row['observed'] == 'active' and row['windows'] == 0, row
    assert json.loads(state_file.read_text())['checkpoint'] == closed_checkpoint
    assert [item['name'] for item in winctl('state')['workspaces']] == names and calculator() is None
    assert (root / 'launches').read_text().splitlines() == counts
    refused = json.loads(wsctl('lifecycle', 'profile', 'focus', code=3))
    assert refused['two']['state'] == 'failed' and 'no incoming profile workspace is verified' in refused['two']['detail'], refused
    assert refused['one']['state'] == refused['three']['state'] == 'failed', refused
    assert json.loads(state_file.read_text()) == retained_state
    assert old_checkpoint.read_bytes() == old_bytes
    assert [item['name'] for item in winctl('state')['workspaces']] == names and calculator() is None
    assert live_projection(neighbor()) == untouched and live_projection(terminal()) == after
    assert command(panes) == process_identity and (root / 'launches').read_text().splitlines() == counts
    record('lifecycle-profile-refuses-parking-without-verified-incoming-workspace')

    # Initialize the supported terminal scope to authorize the requested
    # compact profile. The unsupported neighbor remains independently fenced.
    initialized = json.loads(wsctl('lifecycle', 'checkpoint', '--initialize', '--workspace', 'three'))
    assert initialized['three']['state'] == 'verified', initialized
    assert live_projection(terminal()) == after and command(panes) == process_identity
    departing = json.loads(wsctl('lifecycle', 'profile', 'focus', code=3))
    assert departing['two']['state'] == 'verified' and departing['two']['desired'] == 'parked', departing
    assert departing['three'] == {'state': 'verified', 'desired': 'background'}, departing
    assert departing['one']['state'] == 'failed', departing
    parked_state = json.loads(state_file.read_text())
    assert parked_state['checkpoint'] != previous and old_checkpoint.read_bytes() == old_bytes
    assert [item['name'] for item in winctl('state')['workspaces']] == compact_names and calculator() is None
    assert live_projection(neighbor()) == untouched and live_projection(terminal()) == {**after, 'workspace': 1}
    assert command(panes) == process_identity
    reopened = json.loads(wsctl('lifecycle', 'profile', 'retain', code=3, timeout=60))
    assert reopened['two']['state'] == 'verified' and reopened['two']['desired'] == 'active', reopened
    wsctl('lifecycle', 'set', 'two', 'active')
    assert [item['name'] for item in winctl('state')['workspaces']] == names and calculator() is None
    assert (root / 'launches').read_text().splitlines() == counts
    assert live_projection(neighbor()) == untouched and live_projection(terminal()) == after
    assert command(panes) == process_identity and old_checkpoint.read_bytes() == old_bytes
    record('lifecycle-profile-retains-and-departs-after-native-close', retained_active=True,
           closed_window_saved_as_closed=True, prior_checkpoint_bytes_preserved=True,
           parked_names=compact_names, restored_names=names, no_relaunch=True, neighboring_windows_preserved=True)

    # An explicitly independent application is excluded from the checkpoint.
    # Its configured owner helper must stop the exact live process and window;
    # activation must neither execute the helper nor relaunch that application.
    with (root / 'external.log').open('a') as external_log:
        external_process = subprocess.Popen(['/usr/bin/python3', str(Path(__file__).with_name('window_fixture.py'))],
            env={**os.environ, 'WSCTL_FIXTURE_EXTERNAL': '1'}, stdout=external_log, stderr=external_log)
    def external_window():
        return window(lambda item: item['title'] == 'External integration fixture')
    external = wait_for_window(external_window)
    assert external['pid'] == external_process.pid
    placed = winctl('place', str(external['id']), '--target-json', json.dumps({
        'workspace': 1, 'monitor': 1, 'state': 'normal', 'stage_before_handoff': True,
    }), '--wait', '--timeout', '9')
    assert placed['status'] == 'verified', placed
    external = external_window()
    assert external['workspace'] == 1
    alias = external.get('app_id') or external.get('wm_class')
    assert isinstance(alias, str) and 'externalintegration' in alias.lower(), external
    helper = root / 'stop-external-fixture.py'
    helper.write_text(r"""import json, os, select, signal, subprocess, sys, time
from pathlib import Path
sys.stderr = open(sys.argv[2], 'a')
root = Path(os.environ['XDG_RUNTIME_DIR']).parent
assert root.name.startswith('wsctl-headless-') and os.environ['WAYLAND_DISPLAY'] == 'wsctl-integration'
pid = int(os.environ['WSCTL_EXTERNAL_WINDOW_PID'])
assert pid == int(sys.argv[1])
identity = (Path('/proc') / str(pid) / 'stat').read_text().rsplit(') ', 1)[1].split()
assert int(identity[19]) == int(os.environ['WSCTL_EXTERNAL_START_TICKS'])
wid = int(os.environ['WSCTL_EXTERNAL_WINDOW_ID'])
fd = os.pidfd_open(pid)
try:
    identity = (Path('/proc') / str(pid) / 'stat').read_text().rsplit(') ', 1)[1].split()
    assert int(identity[19]) == int(os.environ['WSCTL_EXTERNAL_START_TICKS'])
    signal.pidfd_send_signal(fd, signal.SIGTERM)
    assert select.select([fd], [], [], 5)[0]
finally:
    os.close(fd)
deadline = time.monotonic() + 5
while time.monotonic() < deadline:
    state = json.loads(subprocess.check_output(['gnome-winctl', 'state', '--json'], timeout=3))
    if all(row['id'] != wid for row in state['windows'] + state.get('other_windows', [])):
        break
    time.sleep(.05)
else:
    raise RuntimeError('fixture external native window remains')
with (root / 'external-stops').open('a') as log:
    log.write(str(wid) + '\n')
""")
    helper.chmod(0o700)
    configuration = lifecycle_config.read_text()
    assert configuration.count('[workspaces.two]\n') == 1
    hook = json.dumps(['/usr/bin/python3', str(helper), str(external_process.pid), str(output / 'external-helper.log')])
    configuration = configuration.replace('[workspaces.two]\n',
        '[workspaces.two]\nexternal_app_ids = ' + json.dumps([alias]) + '\nexternal_stop_argv = {' + json.dumps(alias) + ' = ' + hook + '}\n')
    _write_config(lifecycle_config, configuration)
    captured = json.loads(wsctl('lifecycle', 'checkpoint', '--workspace', 'two'))
    assert captured['two']['state'] == 'verified', captured
    assert external_window() and not (root / 'external-stops').exists()
    parked = json.loads(wsctl('lifecycle', 'set', 'two', 'parked', timeout=30))
    assert parked['observed'] == 'parked', parked
    assert external_process.wait(timeout=5) != 0 and external_window() is None
    assert (root / 'external-stops').read_text().splitlines() == [str(external['id'])]
    assert [item['name'] for item in winctl('state')['workspaces']] == compact_names
    wsctl('lifecycle', 'set', 'two', 'active')
    assert external_window() is None and [item['name'] for item in winctl('state')['workspaces']] == names
    assert (root / 'external-stops').read_text().splitlines() == [str(external['id'])]
    assert live_projection(neighbor()) == untouched and live_projection(terminal()) == after
    assert command(panes) == process_identity
    record('lifecycle-external-owner-stop-without-restore', exact_process_stopped=True,
           no_replay=True, neighboring_windows_preserved=True)
