#!/usr/bin/env python3
"""Opt-in, private-bus headless GNOME placement integration.

No host extension activation, real app profiles, Codex resume, or VM operations.
The test-only control method is injected into a temporary extension copy.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

UUID = 'gnome-winctl-v3@sagecat.local'
APP_ID = 'org.sagecat.WorkspaceIntegration'
TITLE = 'Workspace integration fixture'
STATES = ('normal', 'maximized', 'fullscreen', 'minimized')
# One saved window per line: workspace, monitor, state.
SAVED = (
    (0, 0, 'normal'), (0, 1, 'maximized'), (0, 2, 'fullscreen'),
    (1, 2, 'normal'), (1, 1, 'fullscreen'), (1, 0, 'minimized'),
    (2, 0, 'maximized'), (2, 2, 'minimized'),
)
GEOMETRY = {'x': 40, 'y': 60, 'width': 480, 'height': 320}
TEST_METHOD = '''
    TestControl(requestJson) {
        const request = JSON.parse(requestJson);
        if (request.action === 'ready')
            return JSON.stringify({ready: !Main.layoutManager._startingUp});
        if (request.action === 'setup') {
            Main.overview.hide();
            new Gio.Settings({schema_id: 'org.gnome.mutter'}).set_boolean('dynamic-workspaces', false);
            new Gio.Settings({schema_id: 'org.gnome.mutter'}).set_boolean('workspaces-only-on-primary', false);
            new Gio.Settings({schema_id: 'org.gnome.desktop.wm.preferences'}).set_int('num-workspaces', 3);
            while (global.workspace_manager.n_workspaces < 3)
                global.workspace_manager.append_new_workspace(false, global.get_current_time());
        } else if (request.action === 'activate')
            global.workspace_manager.get_workspace_by_index(request.workspace).activate(global.get_current_time());
        else if (request.action === 'focus')
            return JSON.stringify({
                title: global.display.focus_window?.get_title() ?? null,
                mode: new Gio.Settings({schema_id: 'org.gnome.desktop.wm.preferences'}).get_string('focus-new-windows'),
            });
        else if (request.action === 'unminimize')
            global.display.list_all_windows().find(item => item.get_stable_sequence() === request.id).unminimize();
        else if (request.action === 'move-to-monitor')
            // As a shortcut of the user does.
            global.display.list_all_windows().find(item => item.get_stable_sequence() === request.id)
                .move_to_monitor(request.monitor);
        else if (request.action === 'move-frame')
            // As an application does: GNOME does not take it as the user's choice.
            global.display.list_all_windows().find(item => item.get_stable_sequence() === request.id)
                .move_frame(false, request.x, request.y);
        else if (request.action === 'place-next') {
            this._early = null;
            const created = global.display.connect('window-created', (_display, window) => {
                global.display.disconnect(created);
                GLib.idle_add(GLib.PRIORITY_HIGH, () => {
                    if (!window.get_compositor_private())
                        return GLib.SOURCE_CONTINUE;
                    const width = window.get_frame_rect().width;
                    const answer = JSON.parse(this.PlaceWindow(
                        JSON.stringify({id: window.get_stable_sequence()}), JSON.stringify(request.target)));
                    this._early = {answer, width, id: window.get_stable_sequence(),
                        workspace: window.get_workspace().index()};
                    return GLib.SOURCE_REMOVE;
                });
            });
        } else if (request.action === 'placed-next')
            return JSON.stringify(this._early);
        else throw new Error('unsupported test control');
        return JSON.stringify({ok: true});
    }
'''


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def placement(root: Path, output: Path, call, until, processes, results) -> None:
    """Restore saved windows through the mover and check where each one lands."""
    def state():
        return call('GetState')

    def control(action, **arguments):
        return call('TestControl', json.dumps({'action': action, **arguments}))

    def launch(log, **environment):
        process = subprocess.Popen([sys.executable, str(Path(__file__).with_name('window_fixture.py'))],
                                   stdout=log, stderr=subprocess.STDOUT, env=dict(os.environ, **environment))
        processes.append(process)

    def window(title):
        return next((item for item in state()['windows'] if item['title'] == title), None)

    def place(identifier, target):
        return call('PlaceWindow', json.dumps({'id': identifier}), json.dumps(target))

    def moves(identifier, kind='placed'):
        text = (output / 'gnome-shell.log').read_text()
        return sum(f'gnome-winctl: {kind} stable={identifier} ' in line for line in text.splitlines())

    monitors = sorted(state()['monitors'], key=lambda item: item['index'])
    names = [item['name'] for item in state()['workspaces']]
    identities = [{key: item[key] for key in ('connector', 'vendor', 'product', 'serial')} for item in monitors]
    primary = next(item['index'] for item in monitors if item['primary'])

    def target(workspace, monitor, saved_state, **extra):
        return {'workspace': names[workspace], 'monitor': identities[monitor], 'geometry': GEOMETRY,
                'state': saved_state, **extra}

    def mismatch(identifier, workspace, monitor, saved_state):
        item = next(value for value in state()['windows'] if value['id'] == identifier)
        expected = {'workspace': workspace, 'monitor': monitor, 'state': saved_state}
        observed = {key: item[key] for key in expected}
        area = item['monitor_work_area']
        screen = {key: monitors[monitor][key] for key in ('x', 'y', 'width', 'height')}
        if saved_state in ('normal', 'maximized', 'fullscreen'):
            frame = item['geometry']
            wanted = (area if saved_state == 'maximized' else screen if saved_state == 'fullscreen' else
                      dict(GEOMETRY, x=monitors[monitor]['x'] + GEOMETRY['x'],
                           y=monitors[monitor]['y'] + GEOMETRY['y']))
            if any(abs(frame[key] - wanted[key]) > 3 for key in wanted):
                expected['geometry'], observed['geometry'] = wanted, frame
        return None if observed == expected else {'window': item['title'], 'expected': expected, 'observed': observed}

    def lands(identifier, workspace, monitor, saved_state):
        control('activate', workspace=workspace)
        if saved_state == 'minimized':
            until(lambda: not mismatch(identifier, workspace, monitor, saved_state))
            control('unminimize', id=identifier)
            saved_state = 'normal'
        try:
            until(lambda: not mismatch(identifier, workspace, monitor, saved_state), timeout=10)
        except RuntimeError:
            raise AssertionError(mismatch(identifier, workspace, monitor, saved_state)) from None

    def passed(case):
        results.append({'case': case, 'passed': True})

    focus_file = root / 'state/gnome-winctl/focus-new-windows'
    with (output / 'application.log').open('w') as log:
        launch(log, WSCTL_FIXTURE_EXTERNAL='1')
        own = until(lambda: window('External integration fixture'))
        before = until(lambda: value if (value := control('focus'))['title'] == own['title'] else None)

        keys = [f'saved/window-{number}' for number in range(1, len(SAVED) + 1)]
        call('QuietRestore', 'restore', '200', json.dumps({'app_ids': [APP_ID], 'windows': [
            {'key': key, 'app_ids': [APP_ID], 'workspace': names[saved[0]]} for key, saved in zip(keys, SAVED)]}))
        # One window more than announced stands for one the user opens meanwhile.
        launch(log, WSCTL_FIXTURE_WINDOWS=str(len(SAVED) + 1))
        titles = [f'{TITLE} {number}' for number in range(1, len(SAVED) + 2)]
        listed = until(lambda: found if all(found := [window(title) for title in titles]) else None)
        *titles, extra = titles
        *listed, mine = listed
        # Several workspaces are expected, so every window waits on a hidden one.
        assert {item['workspace_name'] for item in [*listed, mine]} == {names[1]}, listed
        assert state()['active_workspace'] == 0 and control('focus')['title'] == own['title']
        passed('restored-windows-held-on-a-hidden-workspace')

        identifiers = [item['id'] for item in listed]
        for identifier, key, saved in zip(identifiers, keys, SAVED):
            answer = place(identifier, target(*saved, key=key))
            assert answer['status'] in ('applied', 'deferred'), answer
        time.sleep(2)
        assert window(extra)['workspace_name'] == names[0] and not moves(mine['id']), window(extra)
        passed('window-opened-during-the-restore-goes-home')
        assert state()['active_workspace'] == 0, 'placement changed the active workspace'
        after = control('focus')
        assert after == before, (before, after)
        assert not focus_file.exists()
        passed('no-restored-window-took-the-focus')
        call('QuietRestore', 'restore', '0', '{}')

        for identifier, saved in zip(identifiers, SAVED):
            if saved[0] != 0 and saved[2] != 'minimized':
                assert window(titles[identifiers.index(identifier)])['target']['workspace'] == names[saved[0]]
        for workspace in range(len(names)):
            for identifier, saved in zip(identifiers, SAVED):
                if saved[0] == workspace:
                    lands(identifier, *saved)
            time.sleep(1.2)  # A target leaves the list after one visible second.
        assert not [item for item in state()['windows'] if 'target' in item], 'a shown window kept its target'
        assert [moves(identifier) for identifier in identifiers] == [1] * len(SAVED)
        passed('every-window-lands-with-one-move')

        # Disable and enable the third monitor as a disconnect and a reconnect.
        restored = [(identifier, saved[0], saved[1], 'normal' if saved[2] == 'minimized' else saved[2])
                    for identifier, saved in zip(identifiers, SAVED)]
        displaced = [item for item in restored if item[2] == 2]

        def display_config(method, parameters=None):
            from gi.repository import Gio
            return Gio.bus_get_sync(Gio.BusType.SESSION).call_sync(
                'org.gnome.Mutter.DisplayConfig', '/org/gnome/Mutter/DisplayConfig', 'org.gnome.Mutter.DisplayConfig',
                method, parameters, None, Gio.DBusCallFlags.NONE, 5000, None)

        _, physical, full, _ = display_config('GetCurrentState').unpack()
        # Each monitor keeps its current (or only) mode.
        modes = {spec[0]: next((mode[0] for mode in choices if mode[-1].get('is-current')), choices[0][0])
                 for spec, choices, _ in physical}

        def apply(logical):
            from gi.repository import GLib
            entries = [(x, y, scale, transform, is_primary, [(members[0][0], modes[members[0][0]], {})])
                       for x, y, scale, transform, is_primary, members, _ in logical]
            serial = display_config('GetCurrentState').unpack()[0]
            display_config('ApplyMonitorsConfig',
                           GLib.Variant('(uua(iiduba(ssa{sv}))a{sv})', (serial, 1, entries, {})))

        third = identities[2]['connector']
        reduced = [item for item in full if item[5][0][0] != third]
        control('activate', workspace=0)
        apply(reduced)
        until(lambda: len(state()['monitors']) == 2)
        time.sleep(2)
        mover = displaced[0]
        answer = place(mover[0], target(*mover[1:]))
        assert answer['status'] == 'displaced', answer
        counts = [(moves(item[0]), moves(item[0], 'moved back')) for item in restored]
        apply(full)
        until(lambda: len(state()['monitors']) == 3)
        time.sleep(3)
        monitors = sorted(state()['monitors'], key=lambda item: item['index'])
        for item in displaced:
            lands(*item)
        changes = {item[0]: (moves(item[0]) - placed, moves(item[0], 'moved back') - back)
                   for item, (placed, back) in zip(restored, counts)}
        assert changes.pop(mover[0]) == (1, 0), changes  # Its whole target, issued by the pass.
        # GNOME itself returns some windows to a monitor that comes back; the
        # pass moves each of the others once.
        returned = {item[0] for item in displaced} - {mover[0]}
        assert all(change == (0, 0) or identifier in returned and change == (0, 1)
                   for identifier, change in changes.items()), changes
        passed('reconnect-moves-each-displaced-window-once')

        # Move a window the way an application does, so GNOME still prefers the
        # first monitor: only the mover's pass can bring it back to the third.
        def reconnect():
            apply(reduced)
            until(lambda: len(state()['monitors']) == 2)
            time.sleep(2)
            apply(full)
            until(lambda: len(state()['monitors']) == 3)
            time.sleep(3)

        first = identifiers[0]
        third_screen = monitors[2]
        control('move-frame', id=first, x=third_screen['x'] + 20, y=third_screen['y'] + 60)
        until(lambda: next(item for item in state()['windows'] if item['id'] == first)['monitor'] == 2)
        time.sleep(1)
        back = moves(first, 'moved back')
        reconnect()
        until(lambda: next(item for item in state()['windows'] if item['id'] == first)['monitor'] == 2, timeout=5)
        assert moves(first, 'moved back') == back + 1
        passed('reconnect-pass-returns-a-window')

        control('move-to-monitor', id=first, monitor=1)
        time.sleep(1)
        placed, back = moves(first), moves(first, 'moved back')
        reconnect()
        assert next(item for item in state()['windows'] if item['id'] == first)['monitor'] == 1
        assert (moves(first), moves(first, 'moved back')) == (placed, back)
        passed('your-move-stays-after-a-reconnect')

        # Place a window as soon as it exists, before its first size.
        control('activate', workspace=0)
        focused = control('focus')
        control('place-next', target=target(1, 1, 'normal'))
        launch(log, WSCTL_FIXTURE_WINDOWS='1', WSCTL_FIXTURE_TITLE='Early fixture')
        early = until(lambda: control('placed-next'))
        assert early['width'] == 0 and early['answer']['status'] == 'deferred' and early['workspace'] == 1, early
        time.sleep(1.5)
        assert control('focus') == focused and state()['active_workspace'] == 0
        lands(early['id'], 1, 1, 'normal')
        assert moves(early['id']) == 1
        passed('placed-before-the-first-size')

        answer = place(identifiers[0], {**target(0, 0, 'normal'), 'monitor': {**identities[2], 'connector': 'Gone-1',
                                                                             'serial': 'gone'}})
        assert answer['status'] == 'displaced', answer
        lands(identifiers[0], 0, primary, 'normal')
        passed('missing-monitor-opens-on-the-primary-one')


def inside(root: Path, output: Path, companions: bool = False,
           workspace_switch: bool = False, wsctl_source: Path | None = None,
           lifecycle_adapters: bool = False, kitty_executable: Path | None = None,
           lifecycle_chrome: bool = False) -> int:
    if Path(os.environ['XDG_RUNTIME_DIR']) != root / 'runtime' or str(root / 'runtime') not in os.environ.get('DBUS_SESSION_BUS_ADDRESS', ''):
        raise RuntimeError('private runtime and private session bus are required')
    if workspace_switch or lifecycle_adapters or lifecycle_chrome:
        # Shell's login manager requires a bus connection even without logind.
        # The private bus has no activatable services or system manager.
        os.environ['DBUS_SYSTEM_BUS_ADDRESS'] = os.environ['DBUS_SESSION_BUS_ADDRESS']
    results = []
    processes = []

    def call(method, *arguments):
        command = ['gdbus', 'call', '--session', '--dest', 'org.sagecat.GnomeWinCtl1',
                   '--object-path', '/org/sagecat/GnomeWinCtl1', '--method', f'org.sagecat.GnomeWinCtl1.{method}', *arguments]
        result = subprocess.run(command, capture_output=True, text=True, timeout=3)
        if result.returncode:
            raise RuntimeError(result.stderr.strip())
        import ast
        value = ast.literal_eval(result.stdout.replace('(true,)', '(True,)').replace('(false,)', '(False,)'))[0]
        return json.loads(value)

    def until(function, *, timeout=20):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                last = function()
                if last:
                    return last
            except RuntimeError as error:
                last = str(error)
            time.sleep(.1)
        raise RuntimeError(f'condition not met: {last}')

    def state():
        return call('GetState')

    try:
        with (output / 'gnome-shell.log').open('w') as log:
            shell = subprocess.Popen(['gnome-shell', '--headless', '--wayland', '--no-x11', '--sm-disable',
                '--wayland-display=wsctl-integration', '--virtual-monitor=1280x720',
                '--virtual-monitor=1024x768', '--virtual-monitor=800x600'], stdout=log, stderr=subprocess.STDOUT)
            processes.append(shell)
            desktop = until(lambda: state() if shell.poll() is None else (_ for _ in ()).throw(RuntimeError(f'Shell exited {shell.returncode}')), timeout=30)
            until(lambda: call('TestControl', json.dumps({'action': 'ready'}))['ready'], timeout=15)
            call('TestControl', json.dumps({'action': 'setup'}))
            desktop = until(lambda: (value if len(value['workspaces']) == 3 else None) if (value := state()) else None, timeout=10)
            assert len(desktop['monitors']) == 3, desktop['monitors']
            assert len(desktop['workspaces']) == 3, desktop['workspaces']
            assert desktop['build']['revision'] == 'headless-integration', desktop['build']
            results.append({'case': 'private-gnome-three-monitors', 'passed': True, 'build': desktop['build']})
            if lifecycle_chrome:
                from lifecycle_chrome_fixture import run
                with (output / 'tmux.log').open('w') as tmux_log:
                    tmux = subprocess.Popen(['tmux', '-D', '-f', '/dev/null'], stdout=tmux_log, stderr=subprocess.STDOUT)
                    processes.append(tmux)
                    results.extend(run(root, output, wsctl_source, call))
                (output / 'final-desktop.json').write_text(json.dumps(state(), indent=2))
                return int(any(item.get('passed') is not True for item in results))
            if lifecycle_adapters:
                from lifecycle_adapter_fixture import run
                results.extend(run(root, output, wsctl_source, kitty_executable, call))
                (output / 'final-desktop.json').write_text(json.dumps(state(), indent=2))
                return int(any(item.get('passed') is not True for item in results))
            if workspace_switch:
                from workspace_switch_fixture import run
                with (output / 'tmux.log').open('w') as tmux_log:
                    tmux = subprocess.Popen(['tmux', '-D', '-f', '/dev/null'], stdout=tmux_log, stderr=subprocess.STDOUT)
                    processes.append(tmux)
                with (output / 'application.log').open('w') as app_log:
                    app = subprocess.Popen([sys.executable, str(Path(__file__).with_name('window_fixture.py'))],
                                           stdout=app_log, stderr=subprocess.STDOUT)
                    processes.append(app)
                    run(root, output, wsctl_source, results)
                (output / 'final-desktop.json').write_text(json.dumps(state(), indent=2))
                return 0

            placement(root, output, call, until, processes, results)
            if companions:
                from companion_smoke import run
                results.extend(run(root, output))
            (output / 'final-desktop.json').write_text(json.dumps(state(), indent=2))
    except Exception as error:
        results.append({'case': 'integration-error', 'passed': False, 'error': f'{type(error).__name__}: {error}'})
        return_code = 1
    else:
        return_code = int(any(item.get('passed') is False for item in results))
    finally:
        for process in reversed(processes):
            stop(process)
        (output / 'results.json').write_text(json.dumps({'isolated': True, 'cases': results}, indent=2))
    return return_code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='store_true', help='explicitly run the isolated headless desktop')
    parser.add_argument('--companions', action='store_true', help='also test installed apps with disposable profiles')
    parser.add_argument('--workspace-switch', action='store_true', help='exercise the workspace Off/On lifecycle with native GTK windows')
    parser.add_argument('--lifecycle-adapters', action='store_true', help='exercise VSCodium and Kitty lifecycle with disposable native windows')
    parser.add_argument('--lifecycle-chrome', action='store_true', help='exercise native Chrome lifecycle with a disposable shared profile')
    parser.add_argument('--kitty-executable', type=Path, help='installed native Kitty binary for --lifecycle-adapters')
    parser.add_argument('--winctl-source', type=Path, default=Path(__file__).resolve().parents[3] / 'gnome-winctl')
    parser.add_argument('--wsctl-source', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--inside', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.inside:
        return inside(args.inside, args.output, args.companions, args.workspace_switch, args.wsctl_source,
                      args.lifecycle_adapters, args.kitty_executable, args.lifecycle_chrome)
    if not args.run:
        parser.error('--run is required; this is not part of ordinary unit discovery')
    if sum((args.workspace_switch, args.companions, args.lifecycle_adapters, args.lifecycle_chrome)) > 1:
        parser.error('select only one specialized integration scenario')
    if args.lifecycle_adapters and args.kitty_executable is None and (kitty_path := shutil.which('kitty')):
        args.kitty_executable = Path(kitty_path).resolve()
    prereqs = ('gnome-shell', 'dbus-run-session', 'gdbus', 'glib-compile-schemas')
    if args.workspace_switch:
        prereqs += ('gnome-calculator', 'gtk-launch', 'tmux', 'alacritty')
    elif args.lifecycle_chrome:
        prereqs += ('tmux',)
    for command in prereqs:
        if not shutil.which(command, path='/usr/bin:/bin' if args.workspace_switch else None):
            raise RuntimeError(f'missing prerequisite: {command}')
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    output.chmod(0o700)
    (output / 'results.json').write_text(json.dumps({'isolated': True, 'running': True, 'cases': []}))
    (output / 'final-desktop.json').unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix='wsctl-headless-', dir='/tmp') as temporary:
        root = Path(temporary)
        for name in ('runtime', 'config', 'data', 'cache', 'state', 'schemas'):
            (root / name).mkdir(mode=0o700)
        source = args.winctl_source / 'extension' / UUID
        installed = root / 'data/gnome-shell/extensions' / UUID
        shutil.copytree(source, installed)
        extension = installed / 'extension.js'
        source_text = extension.read_text()
        assert source_text.count('<method name="GetCapabilities">') == 1
        assert source_text.count('    GetCapabilities() {') == 1
        text = source_text.replace('<method name="GetCapabilities">', '<method name="TestControl"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>\n    <method name="GetCapabilities">')
        extension.write_text(text.replace('    GetCapabilities() {', TEST_METHOD + '\n    GetCapabilities() {'))
        (installed / 'buildInfo.js').write_text("export const BUILD_REVISION = 'headless-integration';\n")
        for schema in Path('/usr/share/glib-2.0/schemas').iterdir():
            if schema.name.endswith(('.xml', '.override')):
                (root / 'schemas' / schema.name).symlink_to(schema)
        (root / 'schemas/zz-wsctl-integration.gschema.override').write_text(f'''[org.gnome.shell]
enabled-extensions=['{UUID}']
disable-user-extensions=false
[org.gnome.mutter]
dynamic-workspaces=false
[org.gnome.desktop.wm.preferences]
num-workspaces=3
workspace-names=['Integration One','Integration Two','Integration Three']
''')
        subprocess.run(['glib-compile-schemas', '--strict', str(root / 'schemas')], check=True, timeout=10)
        # No standard service directories: the private bus cannot autolaunch a
        # host-profile service or delegate service startup to the user manager.
        config = root / 'session-bus.conf'
        config.write_text(f'''<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN" "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><type>session</type><listen>unix:tmpdir={root / 'runtime'}</listen><auth>EXTERNAL</auth>
<policy context="default"><allow send_destination="*"/><allow receive_sender="*"/><allow own="*"/></policy></busconfig>''')
        env = dict(os.environ, XDG_RUNTIME_DIR=str(root / 'runtime'), XDG_CONFIG_HOME=str(root / 'config'),
            XDG_DATA_HOME=str(root / 'data'), XDG_CACHE_HOME=str(root / 'cache'), XDG_STATE_HOME=str(root / 'state'),
            XDG_CONFIG_DIRS=str(root / 'config'), XDG_DATA_DIRS='/usr/local/share:/usr/share',
            WAYLAND_DISPLAY='wsctl-integration', DISPLAY='', GDK_BACKEND='wayland',
            GSETTINGS_BACKEND='memory', GSETTINGS_SCHEMA_DIR=str(root / 'schemas'),
            GIO_USE_VFS='local', GVFS_DISABLE_FUSE='1', NO_AT_BRIDGE='1', GTK_A11Y='none',
            IBUS_ADDRESS='unix:path=' + str(root / 'runtime/no-ibus'), GTK_IM_MODULE='gtk-im-context-simple',
            LIBGL_ALWAYS_SOFTWARE='1', GALLIUM_DRIVER='llvmpipe',
            GNOME_SHELL_SESSION_MODE='gnome', XDG_SESSION_TYPE='wayland', XDG_CURRENT_DESKTOP='GNOME')
        for key in ('DBUS_SESSION_BUS_ADDRESS', 'GNOME_SETUP_DISPLAY', 'SESSION_MANAGER', 'DESKTOP_AUTOSTART_ID'):
            env.pop(key, None)
        if args.workspace_switch or args.lifecycle_adapters or args.lifecycle_chrome:
            for name in ('home', 'tmp'):
                (root / name).mkdir(mode=0o700)
            env = {key: value for key, value in env.items() if key in {
                'XDG_RUNTIME_DIR', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME',
                'XDG_STATE_HOME', 'XDG_CONFIG_DIRS', 'XDG_DATA_DIRS', 'XDG_SESSION_TYPE',
                'XDG_CURRENT_DESKTOP', 'WAYLAND_DISPLAY', 'DISPLAY', 'GDK_BACKEND',
                'GSETTINGS_BACKEND', 'GSETTINGS_SCHEMA_DIR', 'GIO_USE_VFS', 'GVFS_DISABLE_FUSE',
                'NO_AT_BRIDGE', 'GTK_A11Y', 'IBUS_ADDRESS', 'GTK_IM_MODULE',
                'LIBGL_ALWAYS_SOFTWARE', 'GALLIUM_DRIVER', 'GNOME_SHELL_SESSION_MODE',
            }}
            env.update(HOME=str(root / 'home'), TMUX_TMPDIR=str(root / 'tmp'), TMPDIR=str(root / 'tmp'),
                       PATH=f'{args.winctl_source.resolve() / "bin"}:/usr/bin:/bin', LANG='C.UTF-8')
        with (output / 'driver.log').open('w') as log:
            process = subprocess.Popen(['dbus-run-session', '--config-file', str(config), '--', sys.executable,
                str(Path(__file__).resolve()), '--inside', str(root), '--output', str(output),
                '--wsctl-source', str(args.wsctl_source.resolve()),
                *(['--workspace-switch'] if args.workspace_switch else []),
                *(['--lifecycle-adapters'] if args.lifecycle_adapters else []),
                *(['--lifecycle-chrome'] if args.lifecycle_chrome else []),
                *(['--kitty-executable', str(args.kitty_executable.resolve())] if args.kitty_executable else []),
                *(['--companions'] if args.companions else [])],
                env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                return_code = process.wait(timeout=240 if args.lifecycle_adapters or args.lifecycle_chrome else 180 if args.companions or args.workspace_switch else 100)
            except subprocess.TimeoutExpired:
                return_code = 124
                (output / 'results.json').write_text(json.dumps({'isolated': True, 'cases': [
                    {'case': 'outer-deadline', 'passed': False, 'error': 'private desktop exceeded its outer deadline'},
                ]}, indent=2))
            finally:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
                # The bus leader can exit before another private child. Always
                # terminate any remaining members of this owned process group.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=3)
        return return_code


if __name__ == '__main__':
    raise SystemExit(main())
