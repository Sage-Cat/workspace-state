"""Chrome, VSCodium, Nemo and Alacritty through a power-off, a login and a switch, with disposable profiles."""
from __future__ import annotations

import atexit
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from private_session import OWN, WORKSPACES, Session, write_config

ONE, TWO, THREE = WORKSPACES
REPOSITORY = Path(__file__).resolve().parents[2]
POLICY = f'''version = 1
enabled = true
compact_workspaces = true
[workspaces.one]
name = "{ONE}"
external_app_ids = ["org.sagecat.ExternalIntegration"]
[workspaces.two]
name = "{TWO}"
[workspaces.three]
name = "{THREE}"
'''
# DevTools requests arrive on descriptor 3 and answers leave on 4.
PIPE_LAUNCHER = '''import os, sys
from fcntl import fcntl, F_DUPFD
incoming, outgoing = (fcntl(int(value), F_DUPFD, 5) for value in sys.argv[1:3])
os.dup2(incoming, 3)
os.dup2(outgoing, 4)
os.execv(sys.argv[3], sys.argv[3:])
'''


class Chrome:
    """The first Chrome of the session: it loads the companion, which stays in the profile."""

    def __init__(self, flags: list[str], extension: Path, log):
        request, self.write = os.pipe()
        self.read, answer = os.pipe()
        self.process = subprocess.Popen(
            [sys.executable, '-c', PIPE_LAUNCHER, str(request), str(answer), '/usr/bin/google-chrome', *flags,
             '--remote-debugging-pipe', '--enable-unsafe-extension-debugging', '--no-startup-window'],
            pass_fds=(request, answer), stdout=log, stderr=log)
        os.close(request)
        os.close(answer)
        self.number, self.buffer = 0, b''
        self.companion = self.call('Extensions.loadUnpacked', {'path': str(extension)})['id']
        # Without developer mode the next Chrome of this profile would not run the companion.
        self.open('chrome://extensions/')
        self.evaluate('await chrome.developerPrivate.updateProfileConfiguration({inDeveloperMode: true});')
        self.close()
        self.open(f'chrome-extension://{self.companion}/options.html')

    def open(self, url: str) -> None:
        self.target = self.call('Target.createTarget', {'url': url})['targetId']
        self.session = self.call('Target.attachToTarget', {'targetId': self.target, 'flatten': True})['sessionId']
        # A new page has no address, and no extension calls, until its document is there.
        deadline = time.monotonic() + 10
        while not self.evaluate(f'return location.href.startsWith({json.dumps(url)}) && document.readyState === "complete";'):
            assert time.monotonic() < deadline, url
            time.sleep(.05)

    def close(self) -> None:
        self.call('Target.closeTarget', {'targetId': self.target})

    def keep_companion(self, profile: Path) -> None:
        """Chrome drops what DevTools loaded at its next start. Without that mark it is as loaded by the user."""
        self.process.wait(10)
        document = json.loads((profile / 'Preferences').read_text())
        document['extensions']['settings'][self.companion]['creation_flags'] &= ~0x8000
        (profile / 'Preferences').write_text(json.dumps(document))

    def call(self, method: str, params: dict | None = None, session: str | None = None) -> dict:
        self.number += 1
        os.write(self.write, json.dumps({'id': self.number, 'method': method, 'params': params or {},
                                         **({'sessionId': session} if session else {})}).encode() + b'\0')
        while select.select([self.read], [], [], 15)[0] and (data := os.read(self.read, 1 << 20)):
            *answers, self.buffer = (self.buffer + data).split(b'\0')
            for answer in map(json.loads, answers):
                if answer.get('id') == self.number:
                    assert 'result' in answer, (method, answer)
                    return answer['result']
        raise RuntimeError(f'Chrome did not answer {method}')

    def evaluate(self, body: str):
        result = self.call('Runtime.evaluate', {'expression': f'(async () => {{ {body} }})()', 'awaitPromise': True,
                                                'returnByValue': True}, self.session)
        assert 'exceptionDetails' not in result, result
        return result['result'].get('value')


PAGE = '<!doctype html><title>The same title</title>Fixture'
# Left at its second address, this page tells by its history whether Chrome
# brought its own window back or opened the address anew.
ANEW = 'Opened anew'
KEPT = f"{PAGE}<script>if (location.hash && history.length < 2) document.title = '{ANEW}';</script>"


class Silent(BaseHTTPRequestHandler):
    """A page that never finishes loading."""

    def do_GET(self):
        time.sleep(600)

    def log_message(self, *_):
        pass


class Apps(Session):
    def configure(self) -> None:
        write_config(self.config / 'lifecycle.toml', POLICY)
        self.chrome_flags = [f'--user-data-dir={self.root / "chrome"}', '--no-first-run', '--no-default-browser-check',
                             '--password-store=basic', '--disable-background-networking', '--disable-component-update',
                             '--disable-sync', '--disable-default-apps',
                             '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']
        self.environment['WSCTL_FIXTURE_CHROME'] = json.dumps(self.chrome_flags)
        extension = self.data / 'chrome-extension'
        shutil.copytree(REPOSITORY / 'chrome-extension', extension)
        host = self.root / 'native-host'
        host.write_text(f'#!/bin/sh\nPYTHONPATH={self.source / "src"} exec {sys.executable} -c '
                        '"from workspace_state.native_host import serve; raise SystemExit(serve())"\n')
        host.chmod(0o700)
        manifest = json.loads((REPOSITORY / 'native-messaging/org.sagecat.workspace_state.json.in').read_text())
        hosts = self.root / 'chrome/NativeMessagingHosts'
        hosts.mkdir(parents=True)
        (hosts / 'org.sagecat.workspace_state.json').write_text(json.dumps({**manifest, 'path': str(host)}))
        editor = self.root / 'config/VSCodium/User'
        editor.mkdir(parents=True)
        (editor / 'settings.json').write_text(json.dumps({
            'telemetry.telemetryLevel': 'off', 'update.mode': 'none', 'update.showReleaseNotes': False,
            'extensions.autoUpdate': False, 'extensions.autoCheckUpdates': False, 'git.enabled': False,
            'workbench.startupEditor': 'none', 'security.workspace.trust.enabled': False,
            'http.proxy': 'http://127.0.0.1:9', 'http.proxySupport': 'override'}))
        shutil.copytree(REPOSITORY / 'vscode-extension',
                        self.root / 'home/.vscode-oss/extensions/sagecat.workspace-state-companion-0.1.0')
        nemo = self.root / 'data/nemo-python/extensions'
        nemo.mkdir(parents=True)
        shutil.copy(REPOSITORY / 'nemo-extension/wsctl_nemo_bridge.py', nemo)

    def content(self) -> tuple[dict[str, list], bool]:
        """What the apps show, from a save of every workspace, and whether Chrome opened a page anew."""
        saved = self.lifecycle('checkpoint')
        assert saved == {'notes': [], 'error': None}, saved
        result, anew = {}, False
        for key in ('one', 'two', 'three'):
            folder = self.data / 'lifecycle' / key
            digest = json.loads((folder / 'state.json').read_text())['checkpoint']
            snapshot = json.loads((folder / f'checkpoints/{digest}.json').read_text())['snapshot']
            anew |= ANEW in json.dumps(snapshot)
            result[key] = sorted(map(json.dumps, [
                *[[window.get('type'), [[tab['url'], tab.get('pinned'), tab.get('group')] for tab in window['tabs']],
                   window.get('groups')] for profile in snapshot.get('browsers', {}).get('google_chrome', {}).get('profiles', ())
                  for window in profile['windows']],
                *[[folder['uri'] for folder in window['folders']] for window in (snapshot.get('vscode') or {}).get('windows', ())],
                *[window['locations'] for window in (snapshot.get('file_manager') or {}).get('windows', ())],
                *[[item['session']] for item in snapshot.get('terminals', ())]]))
        return result, anew


def run(root: Path, output: Path, source: Path, call, until, _displays, results: list[dict]) -> None:
    session = Apps(root, output, source, call, until)

    def passed(case, **detail):
        results.append({'case': case, 'passed': True, **detail})
        print(f'{time.monotonic():.1f} {case}', flush=True)

    def undisturbed(seen):
        assert seen['active'] == {0} and seen['focus'] == {OWN}, seen

    session.configure()
    session.lifecycle('apply', 'one=active', 'two=active', 'three=active')
    server = ThreadingHTTPServer(('127.0.0.1', 0), Silent)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    silent = f'http://127.0.0.1:{server.server_port}/silent'
    pages = []
    for name in ('first', 'second', 'third', 'fourth'):
        page = root / f'{name}.html'
        page.write_text(KEPT if name == 'fourth' else PAGE)
        pages.append(page.as_uri())
    # An editor on a folder in /tmp is not saved, because a reboot removes the folder.
    lasting = Path(tempfile.mkdtemp(prefix='wsctl-headless-', dir='/var/tmp'))
    atexit.register(shutil.rmtree, lasting, ignore_errors=True)
    projects = [lasting / name for name in ('alpha', 'beta')]
    folders = [root / 'folders' / name for name in ('gamma', 'delta')]
    for folder in (*projects, *folders):
        folder.mkdir(parents=True)

    with (output / 'application.log').open('a') as log:
        chrome = Chrome(session.chrome_flags, session.data / 'chrome-extension', log)
        chrome.evaluate(f'''
            const pages = {json.dumps(pages)};
            const first = await chrome.windows.create({{url: pages.slice(0, 3)}});
            await chrome.tabs.update(first.tabs[0].id, {{pinned: true}});
            const group = await chrome.tabs.group({{tabIds: [first.tabs[1].id, first.tabs[2].id],
                                                    createProperties: {{windowId: first.id}}}});
            await chrome.tabGroups.update(group, {{title: 'Fixture', color: 'cyan', collapsed: true}});
            const second = await chrome.windows.create({{url: pages[3]}});
            // The group keeps the first address of its tab.
            for (const tab of [first.tabs[1], second.tabs[0]]) {{
                while ((await chrome.tabs.get(tab.id)).status !== 'complete')
                    await new Promise(done => setTimeout(done, 50));
                await chrome.tabs.update(tab.id, {{url: (tab === first.tabs[1] ? pages[1] : pages[3]) + '#read'}});
            }}
            await chrome.windows.create({{url: pages[3], type: 'popup', width: 500, height: 400}});
            await chrome.windows.create({{url: {json.dumps(silent)}}});''')
        chrome.close()
        for command in (['/usr/bin/codium', '--new-window', str(projects[0])],
                        ['/usr/bin/codium', '--new-window', str(projects[1])],
                        ['/usr/bin/nemo', '--no-default-window', '--tabs', *map(str, folders)],
                        ['tmux', 'new-session', '-d', '-s', 'fixture', 'sleep 600'],
                        ['/usr/bin/alacritty', '--title', 'fixture', '-e', 'tmux', 'attach-session', '-t', '=fixture:']):
            subprocess.Popen(command, stdout=log, stderr=log)
            time.sleep(2 if 'codium' in command[0] else .5)
    wanted = {'chrome': 4, 'codeoss': 2, 'nemo': 1, 'alacritty': 1}
    until(lambda: all(len(session.windows(app)) == count for app, count in wanted.items()), timeout=40)
    time.sleep(3)
    spots = {'chrome': [(ONE, 1), (TWO, 0), (TWO, 2), (THREE, 0)], 'codeoss': [(TWO, 1), (THREE, 2)],
             'nemo': [(ONE, 2)], 'alacritty': [(THREE, 1)]}
    for app, places in spots.items():
        for index, (window, (workspace, monitor)) in enumerate(zip(sorted(session.windows(app), key=lambda item: item['id']), places)):
            session.place(window, workspace, monitor, 'maximized' if index % 2 else 'normal',
                          {'x': 20, 'y': 50, 'width': 640, 'height': 480})
    own = session.open_own_window()
    layout = session.arrangement()
    session.focus_own_window()
    content, anew = session.content()
    (output / 'content.json').write_text(json.dumps(content, indent=2))
    assert not anew and all(content.values()), (content, anew)
    passed('real-apps-are-saved')

    def restored(interrupted=False):
        found = session.arrangement()
        session.focus_own_window()
        expected = Counter(layout.values())
        assert Counter(found.values()) == expected, {
            'missing': list((expected - Counter(found.values())).elements()),
            'instead': list((Counter(found.values()) - expected).elements())}
        moves = {item[0]: session.moves(key) for key, item in found.items() if 'external' not in item[0]}
        assert set(moves.values()) == {1}, moves
        after, anew = session.content()
        assert after == content and (interrupted or not anew), (content, after, anew)

    started = time.monotonic()
    saved = session.power_cycle()
    chrome.keep_companion(root / 'chrome/Default')
    took = round(time.monotonic() - started, 1)
    assert saved == {'notes': [], 'error': None}, saved
    started = time.monotonic()
    result, seen = session.watched(session.start('lifecycle', 'login'))
    undisturbed(seen)
    assert result['state'] == 'ready' and seen['tail'] <= 5, (result, seen)
    passed('real-apps-return-after-a-power-cycle', final_save_and_exit=took,
           seconds=round(time.monotonic() - started, 1), after_the_last_window=seen['tail'])
    restored()
    passed('real-apps-have-their-content-and-place')

    others = {item['id'] for item in session.windows() if item['workspace_name'] != TWO}
    result, seen = session.watched(session.start('lifecycle', 'set', 'two', 'parked'))
    undisturbed(seen)
    assert {item['id'] for item in session.windows()} == others, result
    result, seen = session.watched(session.start('lifecycle', 'set', 'two', 'active'))
    undisturbed(seen)
    assert result['state'] == 'ready' and others <= {item['id'] for item in session.windows()}, result
    restored()
    passed('a-parked-workspace-returns-beside-the-open-ones')

    # The power goes off while Chrome windows are half open.
    session.power_cycle()
    login = session.start('lifecycle', 'login')
    until(lambda: any('wsctl-bootstrap' in item['title'] for item in session.windows('chrome')), timeout=30)
    saved = session.power_cycle(login)
    assert saved['error'] is None, saved
    result, seen = session.watched(session.start('lifecycle', 'login'))
    undisturbed(seen)
    assert result['state'] == 'ready', result
    restored(interrupted=True)
    passed('a-power-off-during-a-login-loses-no-content', notes=saved['notes'])
    own.terminate()
