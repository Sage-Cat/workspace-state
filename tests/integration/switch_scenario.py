"""The older off and on of one workspace, with the real window mover."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from private_session import FIXTURE, WORKSPACES, Session

ONE, TWO, THREE = WORKSPACES
APP = 'org.sagecat.switched'
PLACE = ('workspace', 'monitor', 'state', 'geometry')


def run(root: Path, output: Path, source: Path, call, until, _displays, results: list[dict]) -> None:
    session = Session(root, output, source, call, until)
    launchers = root / 'data/applications'
    launchers.mkdir()
    (launchers / f'{APP}.desktop').write_text(
        f'[Desktop Entry]\nType=Application\nName=Switched\n'
        f'Exec=/usr/bin/env WSCTL_FIXTURE_APP={APP} WSCTL_FIXTURE_TITLE=Switched /usr/bin/python3 {FIXTURE}\n')
    (session.config / 'desktop-apps.toml').write_text(
        f'[[apps]]\nid = "switched"\nlabel = "Switched"\naliases = ["{APP}"]\n'
        f'desktop_ids = ["{APP}"]\nexecutables = ["switched"]\n')

    def tmux(*arguments):
        return subprocess.run(['tmux', *arguments], check=True, capture_output=True, text=True, timeout=10).stdout

    def window(app):
        found = session.windows(app)
        assert len(found) <= 1, found
        return found[0] if found else None

    def place(item):
        return {key: item[key] for key in PLACE}

    def switch(target, name):
        session.wsctl('workspace', target, '--', name)
        states = {item['name']: item['state'] for item in
                  json.loads(session.wsctl('workspace', 'list', '--json'))['workspaces']}
        assert states == {**dict.fromkeys(WORKSPACES, 'on'), name: target}, states

    def passed(case):
        results.append({'case': case, 'passed': True})

    until(lambda: (root / f'tmp/tmux-{os.getuid()}/default').is_socket())
    tmux('new-session', '-d', '-s', 'integration', 'sleep 300')
    panes = ('list-panes', '-t', '=integration:', '-F', '#{pane_id} #{pane_pid}')
    process = tmux(*panes)
    with (output / 'application.log').open('w') as log:
        for command in ([sys.executable, str(FIXTURE)], ['/usr/bin/gtk-launch', APP],
                        ['/usr/bin/alacritty', '--title', 'integration', '-e', 'tmux', 'attach-session', '-t',
                         '=integration:']):
            subprocess.Popen(command, stdout=log, stderr=log)
    until(lambda: sum(bool(item['geometry']['width']) for item in session.windows()) == 3)
    session.place(window(APP), TWO, 1, 'maximized', window(APP)['geometry_relative'])
    session.place(window('alacritty'), THREE, 2, 'normal', {'x': 40, 'y': 60, 'width': 600, 'height': 400})
    session.arrangement()
    neighbor, original, terminal = window('org.sagecat.workspaceintegration'), window(APP), window('alacritty')
    assert (original['workspace'], original['monitor'], terminal['workspace'], terminal['monitor']) == (1, 1, 2, 2)

    switch('off', TWO)
    assert not window(APP)
    [archive] = [path for path in (session.data / 'workspaces').glob('*.json') if path.name != 'workspace-order.json']
    kept = archive.read_bytes()
    assert archive.stat().st_mode & 0o777 == 0o600 and json.loads(kept)['phase'] == 'off'
    # Chrome does not run here, so a complete save is not possible.
    session.wsctl('save', '--allow-partial')
    assert archive.read_bytes() == kept and not window(APP)
    passed('off-closes-the-window-and-keeps-it-in-an-archive')

    for _ in range(2):  # Turning on what is on changes nothing.
        switch('on', TWO)
        session.arrangement()
        assert place(window(APP)) == place(original) and session.moves(window(APP)['id']) == 1
        assert len((root / 'launches').read_text().splitlines()) == 1
    passed('on-opens-the-window-once-in-its-place')

    switch('off', THREE)
    assert not window('alacritty') and tmux(*panes) == process
    switch('on', THREE)
    session.arrangement()
    assert window('alacritty')['id'] != terminal['id'] and place(window('alacritty')) == place(terminal)
    assert tmux(*panes) == process
    assert window('org.sagecat.workspaceintegration') == neighbor
    passed('a-terminal-returns-with-its-running-command')
