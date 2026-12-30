"""What wsctl needs from systemd, answered inside the private GNOME session of run_headless.py."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

WORKSPACES = ['Integration One', 'Integration Two', 'Integration Three']
SESSION_STATE = ['systemctl', '--user', 'show', '-p', 'ActiveState', '-p', 'Job', 'graphical-session.target']
FIXTURE = Path(__file__).with_name('window_fixture.py')
OWN = 'External integration fixture'
MARKER = '''import sys
from workspace_state.session_ending import clear_marker, write_marker
assert write_marker("fixture")
print("ready", flush=True)
sys.stdin.read()
clear_marker()
'''
LAUNCHERS = ('gtk-launch', 'alacritty', 'codium', 'nemo', 'google-chrome')
STARTED = 'WSCTL_FIXTURE_STARTED'
APP_SLICE = f'user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice'


def require_private(root: Path) -> None:
    expected = {'HOME': root / 'home', 'TMUX_TMPDIR': root / 'tmp', 'XDG_RUNTIME_DIR': root / 'runtime',
                'XDG_CONFIG_HOME': root / 'config', 'XDG_DATA_HOME': root / 'data'}
    if (any(os.environ.get(key) != str(path) for key, path in expected.items())
            or str(root / 'runtime') not in os.environ.get('DBUS_SESSION_BUS_ADDRESS', '')
            or os.environ.get('DBUS_SYSTEM_BUS_ADDRESS') != os.environ.get('DBUS_SESSION_BUS_ADDRESS')
            or not (root / 'runtime/wsctl-integration').is_socket()):
        raise RuntimeError('this scenario requires the live private GNOME session')


def write_config(path: Path, text: str) -> None:
    """Write a configuration only its owner can change, whatever the umask.

    wsctl refuses a lifecycle configuration that others can write.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(text)


def weight_file(root: Path, pid: int) -> Path:
    return root / 'cgroup' / APP_SLICE / f'fixture-{pid}.service/cpu.weight'


def bridge_systemd() -> None:
    """Every wsctl process of the session loads this: no real unit is read, started or changed."""
    root = Path(os.environ['XDG_RUNTIME_DIR']).parent
    require_private(root)
    run_command = subprocess.run

    def answer(arguments, output='', code=0):
        return subprocess.CompletedProcess(arguments, code, output, '')

    def run(arguments, *args, **kwargs):
        if arguments == SESSION_STATE:
            return answer(arguments, 'ActiveState=active\nJob=\n')
        if arguments[:3] == ['/usr/bin/systemctl', '--user', 'show']:
            units = [item for item in arguments if item.endswith(('.service', '.timer'))]
            return answer(arguments, '\n\n'.join(
                f'Id={unit}\nLoadState=not-found\nActiveState=inactive\nUnitFileState=\nJob=' for unit in units))
        if arguments[:3] == ['/usr/bin/systemctl', '--user', 'set-property']:
            unit, weight = arguments[4], arguments[5].removeprefix('CPUWeight=')
            (root / 'cgroup' / APP_SLICE / unit / 'cpu.weight').write_text(weight + '\n')
            return answer(arguments)
        if arguments[:2] == ['/usr/bin/gnome-extensions', 'list'] and arguments[2:] in (['--enabled'], ['--active']):
            return answer(arguments, 'gnome-winctl-v3@sagecat.local\n')
        if arguments[:1] == ['/usr/bin/systemd-run']:
            split = arguments.index('--')
            command = arguments[split + 1:]
            if not Path(command[0]).name.startswith(LAUNCHERS):
                raise RuntimeError(f'the private session does not start {command[0]}')
            if Path(command[0]).name.startswith('google-chrome'):
                command[1:1] = json.loads(os.environ['WSCTL_FIXTURE_CHROME'])
            environment = dict(item.removeprefix('--setenv=').split('=', 1)
                               for item in arguments[:split] if item.startswith('--setenv='))
            with (root / 'launches').open('a') as log:
                log.write(json.dumps(command) + '\n')
            with (root / 'apps.log').open('a') as log:
                subprocess.Popen(command, stdout=log, stderr=log,
                                 env={**os.environ, **environment, STARTED: str(root)})
            return answer(arguments)
        return run_command(arguments, *args, **kwargs)

    subprocess.run = run

    # The windows share the systemd unit of whoever runs the test, so each
    # process gets a pretended unit of its own.
    from workspace_state import lifecycle_force, lifecycle_runtime

    def cgroup(pid):
        file = weight_file(root, pid)
        if not file.exists():
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text('100\n')
            (file.parent / 'cgroup.procs').write_text(f'{pid}\n')
        return f'/{file.parent.relative_to(root / "cgroup")}'

    for module in (lifecycle_force, lifecycle_runtime):
        module.cgroup, module.CGROUP_ROOT = cgroup, root / 'cgroup'


def started(root: Path) -> set[int]:
    """The processes of the apps that wsctl started in this private session."""
    mark, found = f'{STARTED}={root}'.encode(), set()
    for directory in Path('/proc').glob('[0-9]*'):
        try:
            if mark in (directory / 'environ').read_bytes().split(b'\0'):
                found.add(int(directory.name))
        except OSError:
            pass
    return found


class Session:
    """The commands a scenario gives, as the user or systemd would."""

    def __init__(self, root: Path, output: Path, source: Path, call, until):
        require_private(root)
        self.root, self.output, self.source, self.call, self.until = root, output, source, call, until
        self.config, self.data = root / 'config/workspace-state', root / 'data/workspace-state'
        self.config.mkdir()
        hook = root / 'python'
        hook.mkdir()
        (hook / 'sitecustomize.py').write_text('from private_session import bridge_systemd\nbridge_systemd()\n')
        self.environment = dict(os.environ, PYTHONPATH=f'{hook}:{Path(__file__).parent}')
        (root / 'runtime/workspace-state').mkdir(exist_ok=True, mode=0o700)

    def start(self, *arguments) -> subprocess.Popen:
        with (self.output / 'wsctl.log').open('a') as log:
            log.write(f'$ wsctl {" ".join(arguments)}\n')
            log.flush()
            return subprocess.Popen([str(self.source / 'bin/wsctl'), *arguments], env=self.environment, text=True,
                                    stdout=subprocess.PIPE, stderr=log)

    def finish(self, process, *, code=0, timeout=90) -> str:
        text = process.communicate(timeout=timeout)[0]
        with (self.output / 'wsctl.log').open('a') as log:
            log.write(text + f'exit {process.returncode}\n')
        assert process.returncode == code, (process.args[1:], process.returncode, text)
        return text

    def wsctl(self, *arguments, code=0) -> str:
        return self.finish(self.start(*arguments), code=code)

    def lifecycle(self, *arguments, code=0) -> dict:
        return json.loads(self.wsctl('lifecycle', *arguments, code=code))

    def state(self) -> dict:
        return self.call('GetState')

    def windows(self, app: str = '') -> list[dict]:
        return [item for item in self.state()['windows'] if any(app.lower() in name for name in item['app_ids'])]

    def control(self, action, **arguments):
        return self.call('TestControl', json.dumps({'action': action, **arguments}))

    def place(self, window: dict, workspace: str, monitor: int, state: str, geometry: dict) -> None:
        identity = next(item for item in self.state()['monitors'] if item['index'] == monitor)
        answer = self.call('PlaceWindow', json.dumps({'id': window['id']}), json.dumps({
            'workspace': workspace, 'state': state, 'geometry': geometry,
            'monitor': {key: identity[key] for key in ('connector', 'vendor', 'product', 'serial')}}))
        assert answer['status'] in ('applied', 'deferred'), answer

    def arrangement(self, app: str = '') -> dict[int, tuple]:
        """Where each window is, after its workspace has been shown."""
        def taken(index):
            waiting = [item['id'] for item in self.windows(app) if item['workspace'] == index
                       and item['state'] != 'minimized' and 'target' in item]
            # A window behind another one draws, and takes its place, only when it is seen.
            if waiting:
                self.control('raise', id=waiting[0])
            return not waiting

        for index in range(len(self.state()['workspaces'])):
            self.control('activate', workspace=index)
            self.until(lambda: taken(index))
            time.sleep(.3)
        self.control('activate', workspace=0)
        shell = self.state()
        connectors = {item['index']: item['connector'] for item in shell['monitors']}
        return {item['id']: (item['app_ids'][0], item['workspace_name'], connectors[item['monitor']], item['state'],
                             *(item['geometry_relative'].values() if item['state'] == 'normal' else ()))
                for item in self.windows(app)}

    def moves(self, identifier: int, kind: str = 'placed') -> int:
        text = (self.output / 'gnome-shell.log').read_text()
        return text.count(f'gnome-winctl: {kind} stable={identifier} ')

    def apps(self) -> list[dict]:
        """Every window but the one the user works in."""
        return [item for item in self.windows() if item['title'] != OWN]

    def open_own_window(self) -> subprocess.Popen:
        with (self.output / 'application.log').open('a') as log:
            process = subprocess.Popen([sys.executable, str(FIXTURE)], stdout=log, stderr=log,
                                       env=dict(os.environ, WSCTL_FIXTURE_EXTERNAL='1'))
        self.until(lambda: self.control('focus')['title'] == OWN)
        return process

    def focus_own_window(self) -> None:
        self.control('focus-title', title=OWN)
        self.until(lambda: self.control('focus')['title'] == OWN)

    def kill_apps(self) -> None:
        """Ask every app to end, as systemd does, also one that has no window yet, and kill what is left."""
        def left():
            return {item['pid'] for item in self.apps()} | started(self.root)

        for number in (signal.SIGTERM, signal.SIGKILL):
            for pid in left():
                try:
                    os.kill(pid, number)
                except ProcessLookupError:
                    pass
            deadline = time.monotonic() + 5
            while left() and time.monotonic() < deadline:
                time.sleep(.1)
        assert not left()

    @contextmanager
    def session_ending(self):
        """The mark that the shutdown client leaves at the first sign of a power-off."""
        client = subprocess.Popen([sys.executable, '-c', MARKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, env=dict(os.environ, PYTHONPATH=str(self.source / 'src')))
        assert client.stdout.readline() == 'ready\n'
        try:
            yield
        finally:
            client.communicate('')

    def power_cycle(self, login: subprocess.Popen | None = None) -> dict:
        """The final save, the end of every app, and a new GNOME Shell. `login` is one still under way."""
        with self.session_ending():
            saved = self.lifecycle('checkpoint', '--final')
            if login:  # It begins no step any more, and systemd ends it with the session.
                login.terminate()
                self.finish(login, code=-signal.SIGTERM)
            self.kill_apps()
        self.control('new-shell')
        return saved

    def watched(self, process, code=0) -> tuple[dict, dict]:
        """Follow a restore as the user sees it: their workspace, their focus and what appears."""
        seen = {'active': set(), 'focus': set(), 'on_mine': set(), 'last_window': time.monotonic(), 'windows': 0}
        known = set()
        while process.poll() is None:
            shell = self.state()
            apps = [item for item in shell['windows'] if item['title'] != OWN]
            seen['active'].add(shell['active_workspace'])
            seen['focus'].add(self.control('focus')['title'])
            # A window without a size is not on the screen yet.
            seen['on_mine'] |= {item['id'] for item in apps if item['geometry']['width']
                                and item['workspace'] == shell['active_workspace']}
            seen['windows'] = max(seen['windows'], len(apps))
            if not known.issuperset(item['id'] for item in apps):
                known.update(item['id'] for item in apps)
                seen['last_window'] = time.monotonic()
            time.sleep(.05)
        seen['tail'] = round(time.monotonic() - seen['last_window'], 2)
        return json.loads(self.finish(process, code=code)), seen
