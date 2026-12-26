"""Power-off, login and switches of whole workspaces, with the real window mover and thirty windows."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import subprocess
import time

from private_session import FIXTURE, OWN, WORKSPACES, Session, weight_file, write_config

ONE, TWO, THREE = WORKSPACES
FAMILY = 'org.sagecat.lifecycle'
APPS, EACH = 10, 3
SHARED = 9  # This app has one window on every workspace; the others have all of theirs on one.
STATES = ('normal', 'maximized', 'normal', 'fullscreen')
POLICY = '''version = 1
enabled = true
compact_workspaces = true
[workspaces.one]
name = "{}"
external_app_ids = ["org.sagecat.ExternalIntegration"]
[workspaces.two]
name = "{}"
[workspaces.three]
name = "{}"
[profiles.all]
one = "active"
two = "active"
three = "active"
[profiles.focus]
one = "active"
two = "parked"
three = "background"
'''.format(*WORKSPACES)


class Lifecycle(Session):
    def configure(self) -> None:
        write_config(self.config / 'lifecycle.toml', POLICY)
        launchers = self.root / 'data/applications'
        launchers.mkdir()
        entries = []
        for number in range(APPS):
            name = f'{FAMILY}{number}'
            entries.append(f'[[apps]]\nid = "fixture-{number}"\nlabel = "Fixture {number}"\naliases = ["{name}"]\n'
                           f'desktop_ids = ["{name}"]\nexecutables = ["fixture-{number}"]\n')
            self.launcher(number)
        (self.config / 'desktop-apps.toml').write_text(''.join(entries))

    def launcher(self, number: int, **environment) -> None:
        name = f'{FAMILY}{number}'
        values = {'WSCTL_FIXTURE_APP': name, 'WSCTL_FIXTURE_TITLE': f'Fixture-{number}',
                  'WSCTL_FIXTURE_WINDOWS': EACH, **environment}
        (self.root / f'data/applications/{name}.desktop').write_text(
            f'[Desktop Entry]\nType=Application\nName=Fixture {number}\nExec=/usr/bin/env '
            + ' '.join(f'{key}={value}' for key, value in values.items()) + f' /usr/bin/python3 {FIXTURE}\n')

    def app(self, number: int) -> list[dict]:
        return self.windows(f'{FAMILY}{number}')

    def names(self) -> list[str]:
        return [item['name'] for item in self.state()['workspaces']]

    def opened(self) -> dict[str, str]:
        document = json.loads((self.root / 'runtime/workspace-state/open-workspaces.json').read_text())
        return {key: item['state'] for key, item in document['workspaces'].items()}

    def rows(self) -> dict[str, dict]:
        return {item['id']: item for item in self.lifecycle('list', '--json')['workspaces']}



def home(number: int, window: int) -> str:
    return WORKSPACES[window if number == SHARED else number % 3]


def run(root: Path, output: Path, source: Path, call, until, displays, results: list[dict]) -> None:
    session = Lifecycle(root, output, source, call, until)

    def passed(case, **detail):
        results.append({'case': case, 'passed': True, **detail})
        print(f'{time.monotonic():.1f} {case}', flush=True)

    def undisturbed(seen):
        assert seen['active'] == {0} and seen['focus'] == {OWN}, seen

    def rows(result, **expected):
        found = {row['id']: row for row in result['rows']}
        assert {key: row['state'] for key, row in found.items()} == expected, result
        return {key: row['notes'] for key, row in found.items()}

    session.configure()
    own = session.open_own_window()

    # Nothing is saved yet, so a profile only opens three empty workspaces.
    opened = session.lifecycle('apply', '--profile', 'all')
    assert opened['state'] == 'ready' and session.opened() == dict.fromkeys(('one', 'two', 'three'), 'active'), opened
    for number in range(APPS):
        subprocess.run(['/usr/bin/gtk-launch', f'{FAMILY}{number}'], check=True, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    until(lambda: len(session.apps()) == APPS * EACH, timeout=40)
    for number in range(APPS):
        for index, window in enumerate(sorted(session.app(number), key=lambda item: item['title'])):
            session.place(window, home(number, index), (number // 3 + index) % 3, STATES[(number + index) % 4],
                          {'x': 40 + 8 * number, 'y': 60 + 12 * index, 'width': 480, 'height': 320})
    before = session.arrangement(FAMILY)
    assert Counter(item[1] for item in before.values()) == dict.fromkeys(WORKSPACES, 10), before
    layout = Counter(before.values())
    session.focus_own_window()

    def restored(expected=layout):
        """Every window is back where it was, and the mover was asked once for each."""
        found = session.arrangement(FAMILY)
        assert Counter(found.values()) == expected, {
            'missing': list((expected - Counter(found.values())).elements()),
            'instead': list((Counter(found.values()) - expected).elements())}
        moves = {key: session.moves(key) for key in found}
        assert set(moves.values()) == {1}, moves
        session.focus_own_window()

    # Power off and on.
    saved = session.power_cycle()
    assert saved == {'notes': [], 'error': None}, saved
    result, seen = session.watched(session.start('lifecycle', 'login'))
    undisturbed(seen)
    assert rows(result, one='ready', two='ready', three='ready') and result['state'] == 'ready', result
    assert seen['windows'] == APPS * EACH and seen['tail'] <= 5, seen
    mine = {item['id'] for item in session.apps() if item['workspace'] == 0}
    assert seen['on_mine'] <= mine, (seen, mine)
    restored()
    assert session.lifecycle('list', '--json')['current_profile'] == 'all'
    status = json.loads((root / 'runtime/workspace-state/login-hud-status.json').read_text())
    assert status['overall_state'] == 'ready' and status['operation_state'] == 'completed', status
    passed('every-window-returns-after-a-power-cycle', seconds_after_the_last_window=seen['tail'])
    passed('a-restore-leaves-the-focus-and-the-workspace-alone')

    # A profile closes one workspace and lowers the share of another.
    counts = len((root / 'launches').read_text().splitlines())
    result, seen = session.watched(session.start('lifecycle', 'apply', '--profile', 'focus'))
    undisturbed(seen)
    rows(result, two='ready', three='ready')
    assert session.names() == [ONE, THREE] and session.opened() == {'one': 'active', 'three': 'background'}
    assert Counter(item['workspace_name'] for item in session.apps()) == {ONE: 10, THREE: 10}
    assert len((root / 'launches').read_text().splitlines()) == counts

    def weights(expected):
        found = {number: weight_file(root, session.app(number)[0]['pid']).read_text().strip()
                 for number in expected}
        assert found == expected, found

    weights({0: '100', 2: '20', SHARED: '100'})
    passed('a-profile-parks-one-workspace-and-lowers-another')
    result, seen = session.watched(session.start('lifecycle', 'apply', '--profile', 'all'), code=3)
    undisturbed(seen)
    # The shared app still runs on other workspaces; it cannot be asked for one more window.
    notes = rows(result, two='degraded', three='ready')
    assert notes['two'] in ([f'Fixture {SHARED} is already open on {name}'] for name in (ONE, THREE)), notes
    weights({0: '100', 2: '100', SHARED: '100'})
    assert session.names() == WORKSPACES
    lost = next(item for item in layout if item[0].endswith(str(SHARED)) and item[1] == TWO)
    without = layout - Counter([lost])
    session.launcher(SHARED, WSCTL_FIXTURE_WINDOWS=EACH - 1)
    restored(without)
    passed('a-window-that-does-not-open-is-one-yellow-line')

    # Saves work after a yellow result, and the last of several choices wins.
    assert session.lifecycle('checkpoint') == {'notes': [], 'error': None}
    first = session.start('lifecycle', 'apply', 'two=parked')
    time.sleep(.5)
    second = session.start('lifecycle', 'apply', 'two=active')
    time.sleep(.5)
    third = session.start('lifecycle', 'apply', 'two=parked', 'three=background')
    for process in (first, second, third):
        session.finish(process)
    assert session.opened() == {'one': 'active', 'three': 'background'} and session.names() == [ONE, THREE]
    session.lifecycle('apply', '--profile', 'all')
    restored(without)
    passed('the-last-of-several-choices-wins')

    # An app that is gone and one that refuses to close cost one line at most.
    missing = root / f'data/applications/{FAMILY}1.desktop'
    session.launcher(4, WSCTL_FIXTURE_STAYS='1')
    session.lifecycle('set', 'two', 'parked')
    full = next(item['digest'] for item in session.lifecycle('history', 'two')['generations'] if item['current'])
    text = missing.read_text()
    missing.unlink()
    result = session.lifecycle('set', 'two', 'active', code=3)
    notes = rows(result, two='degraded')
    assert notes['two'] == ['Fixture 1 did not open: no launcher of Fixture 1 is installed'], notes
    assert Counter(item['app_ids'][0][-1] for item in session.apps() if item['workspace_name'] == TWO) == {'4': 3, '7': 3}
    missing.write_text(text)
    started = time.monotonic()
    result = session.lifecycle('set', 'two', 'parked')
    assert not session.app(4) and session.names() == [ONE, THREE], result
    passed('an-app-that-refuses-to-close-is-ended', seconds=round(time.monotonic() - started, 1))
    session.launcher(4)

    # The older save still has every window of the workspace.
    session.lifecycle('recover', 'two', full)
    assert session.opened() == {'one': 'active', 'three': 'active'}
    session.lifecycle('set', 'two', 'active')
    restored(without)
    passed('an-older-save-brings-the-windows-back')

    # The power goes off in the middle of a login.
    session.power_cycle()
    login = session.start('lifecycle', 'login')
    until(lambda: 3 <= len(session.apps()), timeout=30)
    with session.session_ending():
        started = time.monotonic()
        saved = session.lifecycle('checkpoint', '--final')
        took = time.monotonic() - started
        half = json.loads(session.finish(login, code=3))
        session.kill_apps()
    assert saved['error'] is None and took < 5, (saved, took)
    session.new_login()
    result, seen = session.watched(session.start('lifecycle', 'login'))
    undisturbed(seen)
    rows(result, one='ready', two='ready', three='ready')
    restored(without)
    passed('a-power-off-during-a-login-loses-nothing', final_save_seconds=round(took, 1), interrupted=half['state'])

    # One monitor is missing at the next login.
    third = displays.names[2]
    session.power_cycle()
    displays.without(2)
    result, seen = session.watched(session.start('lifecycle', 'login'), code=3)
    undisturbed(seen)
    notes = rows(result, one='degraded', two='degraded', three='degraded')
    assert all('waits for monitor' in note for row in notes.values() for note in row), notes
    there = Counter(item['workspace_name'] for item in session.apps())
    assert there == Counter(item[1] for item in without.elements()), there
    assert session.lifecycle('checkpoint') == {'notes': [], 'error': None}
    displays.complete()
    time.sleep(3)
    found = session.arrangement(FAMILY)
    assert Counter(found.values()) == without, (without - Counter(found.values()), Counter(found.values()) - without)
    moved = {key: session.moves(key) for key, item in found.items() if item[2] == third}
    assert moved and max(moved.values()) <= 2, moved  # To the primary monitor, and once to its own.
    assert {session.moves(key) for key in set(found) - set(moved)} == {1}
    passed('windows-of-a-missing-monitor-move-when-it-is-back', windows=len(moved))
    session.power_cycle()
    rows(session.lifecycle('login'), one='ready', two='ready', three='ready')
    restored(without)
    passed('a-save-without-the-monitor-still-names-it')
    own.terminate()
