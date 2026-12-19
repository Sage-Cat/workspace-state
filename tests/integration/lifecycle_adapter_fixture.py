"""Real VSCodium and Kitty windows on the private Wayland integration bus.

The systemd launch boundary is replaced by a process-group-local launcher.
VSCodium receives only an isolated profile and a synthetic document. Kitty
runs a synthetic Agent Deck-compatible binary with no agent/session execution.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from unittest.mock import patch

from companion_smoke import SkipCompanion, launch, stop, wait_for

WORKSPACE = 'Integration Two'
GROUP = {'profile': 'fixture', 'group': 'fixture/example'}


def _require_private(root: Path) -> None:
    directories = {'HOME': 'home', 'XDG_RUNTIME_DIR': 'runtime', 'XDG_DATA_HOME': 'data',
                   'XDG_CONFIG_HOME': 'config', 'XDG_CACHE_HOME': 'cache', 'XDG_STATE_HOME': 'state',
                   'TMUX_TMPDIR': 'tmp'}
    address = os.environ.get('DBUS_SESSION_BUS_ADDRESS', '')
    if (not root.name.startswith('wsctl-headless-') or any(os.environ.get(key) != str(root / name) for key, name in directories.items())
            or str(root / 'runtime') not in address or os.environ.get('DBUS_SYSTEM_BUS_ADDRESS') != address
            or os.environ.get('WAYLAND_DISPLAY') != 'wsctl-integration'
            or not (root / 'runtime/wsctl-integration').is_socket()):
        raise RuntimeError('refusing lifecycle adapter tests outside a private headless GNOME session')


def _windows(predicate):
    from workspace_state import desktop
    return [window for window in desktop.capture_shell().get('windows', []) if predicate(window)]


def _close(window):
    from workspace_state import desktop
    shell = desktop.capture_shell()
    current = [row for row in shell.get('windows', []) if row['id'] == window['id'] and row['pid'] == window['pid']]
    assert len(current) == 1, 'fixture window identity changed before close'
    target = current[0]
    name = next(row['name'] for row in shell['workspaces'] if row['index'] == target['workspace'])
    desktop.close_window(target['id'], pid=target['pid'], workspace=target['workspace'], name=name, epoch=shell['enable_epoch'])
    wait_for(lambda: not _windows(lambda row: row['id'] == target['id']), seconds=15)


def _place(window):
    from workspace_state import desktop
    from workspace_state.provider_results import native_handoff_token, placement_accepted
    target = {'workspace': 1, 'monitor': 1, 'state': 'normal', 'geometry': {'x':30, 'y':40, 'width':640, 'height':480},
              'coordinate_space': 'monitor', 'clamp': True, 'stage_before_handoff': True}
    result = desktop.move_window_result(window['id'], target, timeout=10)
    assert placement_accepted(result), result
    if result.get('status') != 'verified':
        token = native_handoff_token(result)
        assert token and desktop.wait_for_scoped_handoff(token, time.monotonic() + 15), result
    native = wait_for(lambda: next((row for row in _windows(lambda row: row['id'] == window['id'])
                                    if row['monitor'] == 1 and row['workspace'] == 1), None))
    return native


def _fixture_extension(directory: Path, editor: Path, request: Path, ack: Path) -> None:
    directory.mkdir()
    (directory / 'package.json').write_text(json.dumps({'name': 'lifecycle-fixture', 'publisher': 'example',
        'version': '0.0.1', 'engines': {'vscode': '^1.90.0'}, 'main': './extension.js',
        'activationEvents': ['onStartupFinished'], 'extensionKind': ['ui']}))
    (directory / 'extension.js').write_text('''const vscode = require('vscode');
const fs = require('fs');
const EDITOR = ''' + json.dumps(str(editor)) + ''';
const REQUEST = ''' + json.dumps(str(request)) + ''';
const ACK = ''' + json.dumps(str(ack)) + ''';
function activate(context) {
  let busy = false;
  const timer = setInterval(async () => {
    if (busy || !fs.existsSync(REQUEST)) return;
    busy = true;
    try {
      const operation = fs.readFileSync(REQUEST, 'utf8');
      fs.unlinkSync(REQUEST);
      const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(EDITOR));
      if (operation === 'dirty') {
        const edit = new vscode.WorkspaceEdit();
        edit.insert(doc.uri, new vscode.Position(0, 0), 'unsaved fixture\\n');
        if (!await vscode.workspace.applyEdit(edit)) throw new Error('fixture edit was refused');
      } else if (operation === 'save') {
        if (!await doc.save()) throw new Error('fixture save was refused');
      } else throw new Error('unknown fixture operation');
      fs.writeFileSync(ACK, operation);
    } catch (error) { fs.writeFileSync(ACK, String(error)); }
    finally { busy = false; }
  }, 100);
  context.subscriptions.push({dispose: () => clearInterval(timer)});
}
exports.activate = activate;
''')


def _reap_fixture_editor(profile: Path) -> None:
    """A detached Electron launcher may have exited before a failed fixture."""
    from workspace_state import vscode

    for pid in {window['pid'] for window in _windows(lambda row: bool(vscode.matching_windows({'windows': [row]})))}:
        try:
            descriptor = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            process = Path('/proc') / str(pid)
            argv = (process / 'cmdline').read_bytes().removesuffix(b'\0').split(b'\0')
            expected = os.fsencode(profile)
            scoped = (b'--user-data-dir=' + expected in argv or any(
                key == b'--user-data-dir' and value == expected for key, value in zip(argv, argv[1:])))
            if (not scoped or process.stat().st_uid != os.getuid()
                    or not (process / 'exe').samefile('/usr/share/codium/codium')):
                raise RuntimeError('refusing cleanup without the exact private editor profile')
            signal.pidfd_send_signal(descriptor, signal.SIGTERM)
        except (ProcessLookupError, FileNotFoundError):
            pass
        finally:
            os.close(descriptor)


def codium(root: Path, fixture: Path, output: Path, repo: Path) -> dict:
    from workspace_state import desktop, vscode
    if not Path('/usr/bin/codium').is_file():
        raise SkipCompanion('VSCodium native executable is not installed')
    profile = root / 'codium-profile'
    (profile / 'User').mkdir(parents=True)
    (profile / 'User/settings.json').write_text(json.dumps({
        'telemetry.telemetryLevel': 'off', 'update.mode': 'none', 'update.showReleaseNotes': False,
        'extensions.autoUpdate': False, 'extensions.autoCheckUpdates': False, 'workbench.startupEditor': 'none',
        'workbench.enableExperiments': False, 'security.workspace.trust.enabled': False, 'git.enabled': False,
        'http.proxy': 'http://127.0.0.1:9', 'http.proxySupport': 'override',
        'files.hotExit': 'onExitAndWindowClose', 'window.restoreWindows': 'none',
        'window.title': '${activeEditorShort}${separator}${rootName}',
    }))
    extensions = root / 'home/.vscode-oss/extensions'
    extensions.mkdir(parents=True)
    companion = extensions / 'sagecat.workspace-state-companion-0.1.0'
    shutil.copytree(repo / 'vscode-extension', companion)
    (companion / 'build-info.json').write_text(json.dumps({'revision': 'headless-lifecycle-adapter'}))
    project = fixture / 'synthetic-project'
    project.mkdir()
    editor = project / 'example.txt'
    editor.write_text('Synthetic clean editor state.\n')
    request, ack = root / 'editor-request', root / 'editor-ack'
    _fixture_extension(extensions / 'example.lifecycle-fixture-0.0.1', editor, request, ack)
    flags = ['--extensions-dir', str(extensions), '--ozone-platform=wayland', '--password-store=basic',
             '--proxy-server=http://127.0.0.1:9', '--proxy-bypass-list=<-loopback>',
             '--skip-welcome', '--skip-release-notes', '--disable-workspace-trust', '--wait']
    processes = []
    launches = []

    def launch_editor(command, purpose, **kwargs):
        command = list(command)
        assert command[0] == '/usr/bin/codium', 'provider selected a different editor product'
        assert command[command.index('--user-data-dir') + 1] == str(profile), 'provider selected a nonfixture profile'
        launches.append(list(command))
        processes.append(launch([*command, *flags], output, f'codium-restore-{len(launches)}'))
        return 'fixture-only-editor.service'

    def capture(strict=True):
        return vscode.capture_vscode(desktop.capture_shell(), include_native_ids=True, strict_close=strict)

    def fixture_request(operation):
        ack.unlink(missing_ok=True)
        request.write_text(operation)
        wait_for(lambda: ack.exists(), seconds=15)
        assert ack.read_text() == operation, ack.read_text()

    try:
        processes.append(launch(['/usr/bin/codium', '--user-data-dir', str(profile), '--new-window',
                                 str(project), str(editor), *flags], output, 'codium-initial'))
        def ready():
            states = vscode._states(time.monotonic() + 1)
            if len(states) != 1:
                return None
            state = states[0]
            if (state.get('user_data_dir') == str(profile) and [folder['uri'] for folder in state.get('folders', [])] == [project.as_uri()]
                    and editor.as_uri() in state.get('text_editor_uris', []) and state.get('product') == 'codium'):
                return state
        bridge = wait_for(ready, seconds=40)
        assert bridge['build']['revision'] == 'headless-lifecycle-adapter'
        native = wait_for(lambda: next(iter(_windows(lambda row: bool(vscode.matching_windows({'windows':[row]})))), None), seconds=20)
        native = _place(native)
        saved = capture()
        assert saved['version'] == 2 and len(saved['windows']) == 1
        recipe = saved['windows'][0]
        assert recipe['product'] == 'codium' and recipe['_native_id'] == native['id']
        assert recipe['placement']['workspace_name'] == WORKSPACE and recipe['placement']['monitor'] == 1
        assert editor.as_uri() in vscode.saved_text_editors(recipe)
        fixture_request('dirty')
        wait_for(lambda: vscode._request(bridge['endpoint'], 'state')['dirty_count'] > 0)
        try:
            vscode.verify_switch_close(recipe, strict=True)
        except vscode.UnsafeEditorState:
            pass
        else:
            raise AssertionError('strict editor close accepted a real unsaved document')
        assert _windows(lambda row: row['id'] == native['id']), 'unsaved document window disappeared'
        fixture_request('save')
        wait_for(lambda: not vscode._request(bridge['endpoint'], 'state')['dirty_count'])
        saved = capture()
        recipe = saved['windows'][0]
        vscode.verify_switch_close(recipe, strict=True)
        _close(native)
        wait_for(lambda: not vscode._states(time.monotonic() + 1), seconds=20)
        with patch.object(vscode, 'launch_graphical_service', side_effect=launch_editor):
            result = vscode.restore_vscode(saved, workspace=WORKSPACE, workspace_switch=True, strict=True,
                                           switch_token=uuid.uuid4().hex, timeout=45)
        assert int(result) == 1 and result.results[0].success and len(launches) == 1
        restored = capture()
        assert len(restored['windows']) == 1 and restored['windows'][0]['product'] == 'codium'
        after = restored['windows'][0]
        assert after['_native_id'] != native['id'] and after['placement']['workspace_name'] == WORKSPACE and after['placement']['monitor'] == 1
        assert editor.as_uri() in vscode.saved_text_editors(after)
        _close(next(row for row in _windows(lambda row: row['id'] == after['_native_id'])))
        return {'product': 'codium', 'capture_version': saved['version'], 'unsaved_close_refused': True,
                'restore_verified': True, 'workspace': WORKSPACE, 'monitor': 1, 'launch_count': len(launches)}
    finally:
        for process in reversed(processes):
            stop(process)
        _reap_fixture_editor(profile)


DECK_SOURCE = r'''
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
int main(int argc, char **argv) {
    const char *runtime = getenv("XDG_RUNTIME_DIR"), *marker = getenv("WSCTL_NATIVE_ADAPTER_FIXTURE");
    const char *data = getenv("XDG_DATA_HOME");
    if (!runtime || !marker || strcmp(runtime, marker) || !strstr(runtime, "/wsctl-headless-") || !data) return 90;
    if (argc == 4 && !strcmp(argv[1], "profile") && !strcmp(argv[2], "list") && !strcmp(argv[3], "--json")) {
        puts("{\"success\":true,\"total\":1,\"profiles\":[{\"name\":\"fixture\"}]}"); return 0;
    }
    if (argc == 6 && !strcmp(argv[1], "-p") && !strcmp(argv[2], "fixture") && !strcmp(argv[3], "group") && !strcmp(argv[4], "list") && !strcmp(argv[5], "--json")) {
        puts("{\"groups\":[{\"path\":\"fixture/example\",\"children\":[]}]}"); return 0;
    }
    if (argc != 5 || strcmp(argv[1], "-p") || strcmp(argv[2], "fixture") || strcmp(argv[3], "-g") || strcmp(argv[4], "fixture/example")) return 91;
    char path[4096];
    if (snprintf(path, sizeof(path), "%s/agent-deck/profiles/fixture/state.db", data) >= sizeof(path)) return 92;
    int fd = open(path, O_RDONLY);
    if (fd < 0) return 93;
    if (snprintf(path, sizeof(path), "%s/fixture-dashboard.pid", runtime) >= sizeof(path)) return 94;
    int proof = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0600);
    if (proof < 0) return 95;
    dprintf(proof, "%ld\n", (long)getpid()); close(proof);
    puts("Isolated dashboard fixture; no agents or conversations"); fflush(stdout);
    for (;;) pause();
}
'''


def _exit_fixture_dashboard(root: Path, binary: Path, native: dict) -> None:
    """Simulate deliberately exiting our synthetic dashboard, not its Kitty parent."""
    from workspace_state.capture import _process_identity

    pid = int((root / 'runtime/fixture-dashboard.pid').read_text())
    process = Path('/proc') / str(pid)
    with_identity = os.pidfd_open(pid)
    try:
        identity = _process_identity(pid, Path('/proc'))
        assert process.stat().st_uid == os.getuid() and (process / 'exe').samefile(binary)
        assert identity is not None and identity.parent == native['pid'], 'fixture is not the exact direct Kitty child'
        signal.pidfd_send_signal(with_identity, signal.SIGTERM)
    finally:
        os.close(with_identity)
    wait_for(lambda: not _windows(lambda row: row['id'] == native['id']), seconds=15)


def kitty_dashboard(root: Path, fixture: Path, output: Path, kitty_executable: Path | None) -> dict:
    from workspace_state import desktop, lifecycle_kitty as kitty, lifecycle_session as session
    from workspace_state.checkpoint import CURRENT_VERSION
    from workspace_state.util import CommandError
    if not kitty_executable or not kitty_executable.is_file() or not shutil.which('gcc'):
        raise SkipCompanion('Kitty native binary or gcc fixture compiler is unavailable')
    source, binary = fixture / 'dashboard.c', fixture / 'agent-deck'
    source.write_text(DECK_SOURCE)
    subprocess.run(['/usr/bin/gcc', '-O2', '-Wall', '-Wextra', str(source), '-o', str(binary)], check=True, timeout=15,
                   capture_output=True)
    db = root / 'data/agent-deck/profiles/fixture/state.db'
    db.parent.mkdir(parents=True)
    db.write_text('Synthetic open-file identity; no conversation database')
    config = root / 'config/workspace-state/kitty-dashboard.toml'
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f'version = 1\nkitty_executable = {json.dumps(str(kitty_executable.resolve()))}\nagent_deck_executable = {json.dumps(str(binary))}\n')
    os.environ['WSCTL_NATIVE_ADAPTER_FIXTURE'] = str(root / 'runtime')
    processes = []
    launches = []
    records = {}
    before_effect = lambda: None
    def receipt(key, value):
        records[key] = value
    def launch_kitty(command, purpose, *, workspace_launch=None, **kwargs):
        assert purpose == 'kitty-dashboard' and workspace_launch
        command = list(command)
        assert str(kitty_executable.resolve()) in command and command[-5:] == [str(binary), '-p', GROUP['profile'], '-g', GROUP['group']]
        assert '--session' in command and 'none' in command and 'restore_session_after_logout=no' in command
        launches.append(list(command))
        env = {**os.environ, 'WSCTL_WORKSPACE_LAUNCH': workspace_launch}
        with (output / f'kitty-launch-{len(launches)}.log').open('w') as log:
            processes.append(subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT))
        return 'fixture-only-kitty.service'
    try:
        shell = desktop.capture_shell()
        monitor = shell['monitors'][1]
        relative = {'x':30,'y':40,'width':640,'height':480}
        placement = {'workspace': 1, 'workspace_name': WORKSPACE, 'monitor': 1, 'monitor_identity': monitor['identity'],
                     'state':'normal', 'geometry_relative': relative,
                     'geometry': {**relative, 'x': monitor['x'] + relative['x'], 'y': monitor['y'] + relative['y']}}
        item = {'dashboard': GROUP, 'placement': placement, '_native_id': -1, '_lifecycle_id': 'dashboard'}
        recipe = {'version': CURRENT_VERSION, 'name': 'current', 'desktop': {'workspace_names': desktop.workspace_names(shell=shell)},
                  'sessions': [], 'terminals': [], 'kitty_dashboards': {'provider': 'kitty-dashboard', 'version': 1, 'windows': [item]}}
        with patch.object(kitty, 'launch_graphical_service', side_effect=launch_kitty):
            session.restore_workspace(WORKSPACE, recipe, uuid.uuid4().hex, before_effect=before_effect, record=receipt)
            captured = session.capture_workspace(WORKSPACE)
            assert len(captured['kitty_dashboards']['windows']) == 1
            first = captured['kitty_dashboards']['windows'][0]
            assert first['dashboard'] == GROUP and first['placement']['monitor'] == 1
            session.restore_workspace(WORKSPACE, recipe, uuid.uuid4().hex, before_effect=before_effect, record=receipt, receipts=records)
            assert len(launches) == 1, 'retry launched a duplicate dashboard'
            entry = session.prepare_park(WORKSPACE, uuid.uuid4().hex)
            try:
                session.close_workspace(entry, before_effect=before_effect, record=receipt)
            except CommandError as error:
                assert 'manually' in str(error), error
            else:
                raise AssertionError('Kitty pane closure was incorrectly authorized')
            native = next(row for row in _windows(kitty.matches) if row['id'] == first['_native_id'])
            # Native Kitty close can present a confirmation for the foreground
            # process. Simulate the explicit user exit without bypassing it.
            _exit_fixture_dashboard(root, binary, native)
            session.close_workspace(entry, before_effect=before_effect, record=receipt)
            session.restore_workspace(WORKSPACE, entry['snapshot'], uuid.uuid4().hex, before_effect=before_effect, record=receipt)
            reopened = session.capture_workspace(WORKSPACE)['kitty_dashboards']['windows']
            assert len(reopened) == 1 and reopened[0]['dashboard'] == GROUP and reopened[0]['_native_id'] != first['_native_id']
            assert reopened[0]['placement']['monitor'] == 1 and len(launches) == 2
            _exit_fixture_dashboard(root, binary, next(row for row in _windows(kitty.matches) if row['id'] == reopened[0]['_native_id']))
        return {'synthetic_dashboard': True, 'capture_verified': True, 'manual_close_required': True,
                'restore_verified': True, 'duplicate_retry_avoided': True, 'workspace': WORKSPACE, 'monitor': 1,
                'launch_count': len(launches)}
    finally:
        for process in reversed(processes):
            stop(process)
        os.environ.pop('WSCTL_NATIVE_ADAPTER_FIXTURE', None)


def run(root: Path, output: Path, repo: Path, kitty_executable: Path | None, call) -> list[dict]:
    _require_private(root)
    if Path(output).resolve().is_relative_to('/tmp'):
        raise RuntimeError('use a private nonvolatile evidence directory for the synthetic project and native fixture')
    sys.path.insert(0, str(repo / 'src'))
    call('TestControl', json.dumps({'action': 'activate', 'workspace': 1}))
    results = []
    with tempfile.TemporaryDirectory(prefix='lifecycle-native-', dir=output) as temporary:
        fixture = Path(temporary)
        for name, test in [('vscodium-lifecycle-native', lambda: codium(root, fixture, output, repo)),
                           ('kitty-dashboard-lifecycle-native', lambda: kitty_dashboard(root, fixture, output, kitty_executable))]:
            try:
                details = test()
                results.append({'case': name, 'passed': True, **details})
            except SkipCompanion as error:
                results.append({'case': name, 'skipped': True, 'reason': str(error)})
            except Exception as error:
                import traceback
                traceback.print_exc()
                results.append({'case': name, 'passed': False, 'error': f'{type(error).__name__}: {error}'})
            (output / 'native-adapter-results.json').write_text(json.dumps(results, indent=2))
    return results
