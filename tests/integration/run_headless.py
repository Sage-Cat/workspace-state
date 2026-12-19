#!/usr/bin/env python3
"""Opt-in, private-bus headless GNOME placement integration and fault injection.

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
        else if (request.action === 'fail-next') {
            const original = this._applyResolvedPlacement;
            this._applyResolvedPlacement = (window, target) => {
                this._applyResolvedPlacement = original;
                throw new Error('injected isolated compositor failure');
            };
        } else throw new Error('unsupported test control');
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
        return json.loads(value) if method not in {'ExpectWindow', 'CancelExpectation'} else value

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

    def status(token):
        return call('ExpectationStatus', token)

    def terminal(token, expected):
        value = status(token)
        if value['status'] == expected:
            return value
        if value['status'] in {'failed', 'cancelled', 'expired', 'unknown', 'verified'}:
            raise ValueError(f'expected {expected}: {value}')
        return None

    def place(identifier, workspace, monitor=0):
        return call('PlaceWindow', json.dumps({'id': identifier}), json.dumps({
            'workspace': workspace, 'monitor': monitor,
            'geometry': {'x': 40, 'y': 60, 'width': 480, 'height': 320},
            'coordinate_space': 'monitor', 'state': 'normal', 'clamp': True,
        }))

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

            with (output / 'application.log').open('w') as app_log:
                app = subprocess.Popen([sys.executable, str(Path(__file__).with_name('window_fixture.py'))], stdout=app_log, stderr=subprocess.STDOUT)
                processes.append(app)
                window = until(lambda: next((item for item in state()['windows'] if item['title'] == 'Workspace integration fixture'), None))
                identifier = window['id']
                result = place(identifier, 0, 1)
                verified = until(lambda: terminal(result['token'], 'verified'))
                assert verified['window']['monitor'] == 1
                results.append({'case': 'native-window-verified-placement', 'passed': True})

                # Resize on the active workspace before handing the window to
                # an inactive one. State/monitor flags alone can precede the
                # client's smaller frame acknowledgement.
                for monitor in (0, 2):
                    result = call('PlaceWindow', json.dumps({'id': identifier}), json.dumps({
                        'workspace': 0, 'monitor': monitor, 'state': 'maximized',
                    }))
                    verified = until(lambda: terminal(result['token'], 'verified'))
                    frame = verified['window']['geometry']
                    area = verified['window']['monitor_work_area']
                    assert all(abs(frame[key] - area[key]) <= 3 for key in ('x', 'y', 'width', 'height')), verified
                result = call('PlaceWindow', json.dumps({'id': identifier}), json.dumps({
                    'workspace': 1, 'monitor': 2, 'state': 'maximized',
                }))
                assert result['deferred'] is False, result
                verified = until(lambda: terminal(result['token'], 'verified'))
                assert state()['active_workspace'] == 0, 'settled handoff stole workspace activation'
                assert verified['window']['workspace'] == 1
                results.append({'case': 'maximized-resize-before-inactive-handoff', 'passed': True})

                result = place(identifier, 0, 1)
                until(lambda: terminal(result['token'], 'verified'))

                result = place(identifier, 1, 2)
                assert result['status'] == 'deferred' and result['placed'] is False, result
                assert state()['active_workspace'] == 0, 'placement stole workspace activation'
                call('TestControl', json.dumps({'action': 'activate', 'workspace': 1}))
                verified = until(lambda: terminal(result['token'], 'verified'))
                assert verified['window']['monitor'] == 2
                results.append({'case': 'deferred-placement-owned-through-activation', 'passed': True})

                result = place(identifier, 2)
                assert result['status'] == 'deferred', result
                call('TestControl', json.dumps({'action': 'fail-next'}))
                call('TestControl', json.dumps({'action': 'activate', 'workspace': 2}))
                failed = until(lambda: terminal(result['token'], 'failed'))
                assert 'injected' in failed['message'], failed
                results.append({'case': 'replay-failure-reaches-original-token', 'passed': True})

                result = place(identifier, 0)
                assert result['status'] == 'deferred', result
                before_cancel = next(item for item in state()['windows'] if item['id'] == identifier)
                assert call('CancelExpectation', result['token']) is True
                call('TestControl', json.dumps({'action': 'activate', 'workspace': 0}))
                time.sleep(.5)
                assert status(result['token'])['status'] == 'cancelled'
                after_cancel = next(item for item in state()['windows'] if item['id'] == identifier)
                assert after_cancel['monitor'] == before_cancel['monitor'], (before_cancel, after_cancel)
                assert after_cancel['geometry'] == before_cancel['geometry'], (before_cancel, after_cancel)
                results.append({'case': 'cancelled-placement-does-not-replay', 'passed': True})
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
