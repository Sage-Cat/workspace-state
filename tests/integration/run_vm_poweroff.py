#!/usr/bin/python3
"""Observe a genuine power-off cycle in the disposable scale guest.

This helper never requests power-off or closes applications. An external
operator shuts the guest down after ``watch`` is running (GNOME menu,
``systemctl poweroff`` or ``sudo shutdown now``; ``--method abrupt`` cycles use
``systemctl poweroff --force`` or a QMP ``quit``), then boots the same VM and
invokes ``verify``.

Shutdown is a bounded best-effort save, not a transaction. A clean cycle must
show exactly one final save in the previous boot's session-agent journal,
finished before the first application unit was stopped, and a snapshot whose
capture provenance says ``final-save``. An abrupt cycle must show no final
save and restore from the last periodic snapshot.
"""
from __future__ import annotations

import argparse
from collections import Counter
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import uuid

import run_vm_scale as f

ROOT = f.ROOT / 'poweroff'
AGENT_UNIT = 'wsctl-gnome-session.service'
# Journal lines written by the session agent (stdout of AGENT_UNIT).
FINAL_STARTED = re.compile(r'^wsctl: final save started; trigger=(query-end-session|prepare-for-shutdown|end-session); '
                           r'budget=(\d+(?:\.\d+)?)s')
FINAL_FINISHED = re.compile(r'^wsctl: final save finished; rc=(-?\d+); elapsed=(\d+(?:\.\d+)?)s')
FINAL_DEADLINE = re.compile(r'^wsctl: final save stopped at deadline; elapsed=(\d+(?:\.\d+)?)s')
LOCK_RELEASED = 'wsctl: logind delay lock released'
GNOME_CANCEL = 'wsctl: GNOME CancelEndSession'
GNOME_END_SESSION = 'wsctl: GNOME EndSession'
ABRUPT_SOURCES = {'auto-save', 'manual-save'}
# First stop of an application unit or scope by the user manager.
APP_UNIT_PREFIXES = ('wsctl-app-', 'app-', 'tmux-spawn-', 'snap.', 'org.gnome.Shell@')
APP_STOP_PATTERN = '^Stopping (?:' + '|'.join(re.escape(prefix) for prefix in APP_UNIT_PREFIXES) + ')'
APP_STOP = re.compile(APP_STOP_PATTERN)
# Orderly shutdown lines: systemd-logind's "System is powering down" or PID 1's
# shutdown/poweroff target. A forced power-off never writes them.
LOGIND_ORDERLY_PATTERN = r'System is powering down'
PID1_ORDERLY_PATTERN = r'Reached target (?:shutdown|poweroff)\.target'
LOGIND_ORDERLY = re.compile(LOGIND_ORDERLY_PATTERN)
PID1_ORDERLY = re.compile(PID1_ORDERLY_PATTERN)
LOGIND_UNIT = 'systemd-logind.service'
CHECKPOINT_UNIT = 'wsctl-checkpoint.service'
CHECKPOINT_RUN = re.compile(r'^wsctl: checkpoint (?:saved|unchanged)')
GNOME_SESSION_SIGNAL = re.compile(r'^wsctl: GNOME (QueryEndSession|EndSession)\b')
LOGIND_PREPARE = re.compile(r'^wsctl: logind PrepareForShutdown\((true|false)\)')
FINAL_TRIGGER = re.compile(r'^wsctl: final save started; trigger=([^;\s]+)')
DEFAULT_WATCH_TIMEOUT = 900.0
METHODS = ('gnome-menu', 'systemctl-poweroff', 'sudo-shutdown', 'abrupt')
ELAPSED_SLACK = 1.0        # seconds over the budget tolerated in the logged and measured elapsed time
BUDGET_TOLERANCE = 0.1
PERIODIC_MAX_AGE = 360.0   # five-minute timer plus a minute of tolerance
TIME_SLACK = 1.0           # snapshot timestamps have one-second precision
LIMITS = ['23 conversation workers are synthetic; real Codex authentication is not exercised',
          'Cloud mounts and the command VM display profile are synthetic',
          'Positive results require the matching host QMP exit artifact, the previous-boot session-agent journal and a clean previous-boot user-manager journal']


def is_abrupt(before):
    return before.get('method') == 'abrupt' or before.get('abrupt') is True


def expected_budget(delay_seconds):
    """The agent's final-save budget: min(20 s, InhibitDelayMaxSec - 3 s), at least 1 s."""
    return max(1.0, min(20.0, delay_seconds - 3.0))


def logind_facts():
    """Guest logind delay and the agent's inhibitor, recorded at preparation."""
    raw = f.run('busctl', '--system', 'get-property', 'org.freedesktop.login1', '/org/freedesktop/login1',
                'org.freedesktop.login1.Manager', 'InhibitDelayMaxUSec', timeout=15)
    fields = raw.split()
    if len(fields) != 2 or fields[0] != 't' or not fields[1].isdigit():
        raise RuntimeError('Unexpected InhibitDelayMaxUSec reply: ' + raw)
    listing = f.run('systemd-inhibit', '--list', '--no-pager', '--no-legend', timeout=15)
    inhibitors = [{'line': ' '.join(line.split()), 'mode': line.split()[-1]}
                  for line in listing.splitlines() if 'workspace-state' in line]
    return {'inhibit_delay_max_usec': int(fields[1]), 'inhibitors': inhibitors}


def logind_failures(facts):
    inhibitors = facts.get('inhibitors') or []
    failures = []
    if not any(item['mode'] == 'delay' and 'shutdown' in item['line'] for item in inhibitors):
        failures.append('The session agent holds no shutdown delay lock (workspace-state, delay)')
    if any(item['mode'] == 'block' for item in inhibitors):
        failures.append('The session agent holds a blocking inhibitor')
    return failures


def cycle_facts():
    """Guest facts every cycle records at preparation: logind budget inputs and old files.

    This only records. Preparation may run on a release before M5, which holds a
    block lock, so the lock mode is judged by ``require_new_agent_lock`` only where
    the agent is expected to be the new one.
    """
    return {'logind': logind_facts(), 'shutdown_files': shutdown_files()}


def require_new_agent_lock(facts):
    """Refuse a guest whose agent lacks the M5 delay lock or still holds a block lock."""
    failures = logind_failures(facts['logind'])
    if failures:
        raise RuntimeError('; '.join(failures))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read(path):
    return json.loads(path.read_text())


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def boot():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def run_directory():
    identifier = read(ROOT / 'active.json')['run_id']
    if not isinstance(identifier, str) or not identifier or any(c not in '0123456789abcdef-' for c in identifier):
        raise RuntimeError('Invalid poweroff run identity')
    return ROOT / identifier


def guest_environment():
    if socket.gethostname() != 'wsctl-validation' or f.run('systemd-detect-virt') != 'kvm':
        raise RuntimeError('Refusing outside wsctl-validation KVM guest')
    consent = read(f.ROOT / 'consent.json')
    if consent.get('hostname') != 'wsctl-validation' or consent.get('synthetic_only') is not True:
        raise RuntimeError('Disposable fixture consent is missing')
    for line in f.run('systemctl', '--user', 'show-environment').splitlines():
        key, separator, value = line.partition('=')
        if separator and key in {'DISPLAY', 'XAUTHORITY'}:
            os.environ[key] = value
    os.environ.update(PATH=str(Path.home() / '.local/bin') + ':' + os.environ['PATH'],
                      XDG_RUNTIME_DIR=f'/run/user/{os.getuid()}',
                      DBUS_SESSION_BUS_ADDRESS=f'unix:path=/run/user/{os.getuid()}/bus',
                      WAYLAND_DISPLAY='wayland-0', XDG_SESSION_TYPE='wayland')
    dirs = os.environ.get('XDG_DATA_DIRS', '/usr/local/share:/usr/share').split(':')
    if '/var/lib/snapd/desktop' not in dirs:
        dirs.append('/var/lib/snapd/desktop')
    os.environ['XDG_DATA_DIRS'] = ':'.join(dirs)
    release = (Path.home() / '.local/bin/wsctl').resolve().parent.parent
    if not (release / 'src/workspace_state').is_dir():
        raise RuntimeError('Installed workspace-state release is missing')
    sys.path.insert(0, str(release / 'src'))
    return str(release)


def native_inventory(shell):
    counts = Counter((str(w.get('wm_class')), tuple(sorted(w.get('app_ids') or [])))
                     for w in shell['windows'])
    return sorted([[name, list(ids), count] for (name, ids), count in counts.items()])


def require_fixture_inventory(snapshot, shell, conversation_ids):
    """Never promote an already duplicated or unmanaged desktop to expected state."""
    from workspace_state.social_apps import APPS, configured_apps, matching_windows
    apps = configured_apps()
    app_ids = {app.id for app in apps}
    if len(app_ids) != len(apps) or not {app.id for app in APPS}.issubset(app_ids):
        raise RuntimeError('Configured fixture applications are incomplete or ambiguous')
    records = snapshot.get('social_apps', {})
    if set(records) != app_ids or any(record.get('mode') != 'windowed' or record.get('running') is not True
                                    or len(record.get('windows', [])) != 1 for record in records.values()):
        raise RuntimeError('Every configured fixture application must have exactly one captured visible window')
    panes = [p for s in snapshot.get('sessions', []) for w in s['windows'] for p in w['panes']]
    identities = [(p.get('codex') or {}).get('session_id') for p in panes if p.get('codex')]
    windows = [window for profile in snapshot.get('browsers', {}).get('google_chrome', {}).get('profiles', [])
               for window in profile.get('windows', [])]
    captured = {'terminals': len(snapshot.get('terminals', [])), 'sessions': len(snapshot.get('sessions', [])),
                'conversations': len(identities), 'chrome_windows': len(windows),
                'chrome_tabs': sum(len(w.get('tabs', [])) for w in windows),
                'chrome_groups': sum(len(w.get('groups', [])) for w in windows),
                'nemo_windows': len(snapshot.get('file_manager', {}).get('windows', [])),
                'code_windows': len(snapshot.get('vscode', {}).get('windows', []))}
    required = {'terminals': 6, 'sessions': 10, 'conversations': 23, 'chrome_windows': 7,
                'chrome_tabs': 42, 'chrome_groups': 3, 'nemo_windows': 4, 'code_windows': 1}
    if captured != required:
        raise RuntimeError('Fixture capture counts differ: ' + repr({'expected': required, 'actual': captured}))
    if len(set(identities)) != 23 or set(identities) != set(conversation_ids):
        raise RuntimeError('Fixture requires 23 exact, unique synthetic conversation identities')
    native = shell['windows']
    if len({window['id'] for window in native}) != len(native):
        raise RuntimeError('Native window inventory has duplicate identities')
    claims = Counter()
    counts = {}
    categories = {
        'Alacritty': (6, lambda w: str(w.get('wm_class')).lower() == 'alacritty'),
        'Chrome': (7, lambda w: 'google-chrome' in str(w.get('app_ids'))),
        'Nemo': (4, lambda w: str(w.get('wm_class')).lower() == 'nemo'),
        'Code': (1, lambda w: str(w.get('wm_class')).lower() == 'com.microsoft.vscode'),
        'viewer': (1, lambda w: str(w.get('wm_class')).lower() == 'remote-viewer'),
    }
    for name, (count, predicate) in categories.items():
        selected = [window for window in native if predicate(window)]
        counts[name] = len(selected)
        if len(selected) != count:
            raise RuntimeError(f'Fixture needs exactly {count} native {name} windows; observed {len(selected)}')
        claims.update(window['id'] for window in selected)
    for app in apps:
        selected = matching_windows(app, shell)
        counts[app.id] = len(selected)
        if len(selected) != 1:
            raise RuntimeError(f'Fixture needs exactly one native {app.id} window; observed {len(selected)}')
        claims.update(window['id'] for window in selected)
    invalid = [window for window in native if claims[window['id']] != 1]
    total = 23 + len(apps) - len(APPS)
    if invalid or len(native) != total:
        raise RuntimeError('Unmanaged or ambiguously owned native fixture windows: ' + repr(invalid))
    return {'captured': captured, 'native': counts, 'configured_apps': sorted(app_ids),
            'native_windows': len(native), 'required_native_windows': total}


def native_placement_failures(expected, actual):
    from workspace_state.provider_results import placement_matches
    remaining = list(actual['windows'])
    failures = []
    for window in expected['windows']:
        index = next((i for i, candidate in enumerate(remaining)
                      if native_inventory({'windows': [candidate]}) == native_inventory({'windows': [window]})
                      and placement_matches(candidate, window, tolerance=3)
                      and all(candidate.get('monitor_identity', {}).get(key)
                              == window.get('monitor_identity', {}).get(key)
                              for key in ('connector', 'edid_hash'))), None)
        if index is None:
            failures.append({'reason': 'native app placement missing', 'expected': window})
        else:
            remaining.pop(index)
    failures.extend({'reason': 'unexpected native app window', 'actual': window} for window in remaining)
    return failures


def chrome_identity(observed):
    if not isinstance(observed, list) or not observed:
        raise RuntimeError('Browser observation is not a window list')
    return sorted([{
        'id': w['id'],
        'groups': sorted((g['id'], g.get('title', ''), g.get('color'), g.get('collapsed')) for g in w['groups']),
        'tabs': [(t['id'], t['url'], t['groupId'], t['index']) for t in w['tabs']],
    } for w in observed], key=lambda w: w['id'])


def settled_chrome(timeout=15, *, expected_urls=None):
    """Wait for fixture navigation without substituting intended URLs for loaded ones.

    Pending intent is evidence to wait, never a substitute for the loaded URL.
    Legacy controllers lacking navigation status cannot establish completion.
    """
    deadline = time.monotonic() + timeout
    structure = None
    stable = None
    pending_intent = {}
    prefixes = ('about:blank#scale-', 'http://127.0.0.1:18765/scale/')
    intended = None
    if expected_urls is not None:
        intended = {item['id']: item['url'] for item in expected_urls}
        if len(intended) != 42 or len(expected_urls) != 42 or any(
                not isinstance(url, str) or not url.startswith(prefixes) for url in intended.values()):
            raise RuntimeError('Fixture mutation lacks 42 exact intended tab URLs')
    while True:
        observed = f.observe_chrome()
        identity = chrome_identity(observed)
        if (len(identity) != 7 or len({w['id'] for w in identity}) != 7
                or sum(len(w['tabs']) for w in identity) != 42
                or len({t[0] for w in identity for t in w['tabs']}) != 42):
            raise RuntimeError('Browser fixture counts changed while awaiting loaded URLs')
        current_structure = [(w['id'], w['groups'], [(t[0], t[2], t[3]) for t in w['tabs']])
                             for w in identity]
        if structure is not None and current_structure != structure:
            raise RuntimeError('Browser window/tab/group identities changed while awaiting loaded URLs')
        structure = current_structure
        ready = True
        loaded = {}
        for window in observed:
            for tab in window['tabs']:
                url, pending = tab.get('url', ''), tab.get('pendingUrl', '')
                if tab.get('status') not in {'loading', 'complete'} or 'pendingUrl' not in tab:
                    raise RuntimeError('Fixture controller must expose navigation status and pending URLs')
                if ((url and not url.startswith(prefixes)) or
                        (pending and not pending.startswith(prefixes))):
                    raise RuntimeError('Refusing non-fixture browser content while awaiting loaded URLs')
                if pending:
                    if tab['id'] in pending_intent and pending_intent[tab['id']] != pending:
                        raise RuntimeError('Pending fixture navigation changed while awaiting loaded URLs')
                    pending_intent[tab['id']] = pending
                if not url or pending or tab.get('status') == 'loading':
                    ready = False
                elif tab['id'] in pending_intent and url != pending_intent[tab['id']]:
                    raise RuntimeError('Loaded fixture URL differs from its observed pending intent')
                loaded[tab['id']] = url
        if ready and intended is not None and loaded != intended:
            raise RuntimeError('Loaded fixture URLs differ from the exact requested mutation')
        if ready and identity == stable:
            return observed
        stable = identity if ready else None
        if time.monotonic() >= deadline:
            raise RuntimeError('Fixture browser URLs did not settle before the bounded deadline')
        time.sleep(.2)


def evolve():
    pre = f.observe_chrome()
    # Lazily restored background tabs report 'unloaded' after a reboot; reload them first.
    warm = f.observe_chrome('warm-synthetic')
    if not isinstance(warm, dict) or 'error' in warm:
        raise RuntimeError('Browser warm-up failed: ' + repr(warm))
    # Slow-pages mode delays each reload by 3 s, so the default 15 s settle is too short.
    before = settled_chrome(timeout=60)
    if chrome_identity(pre) != chrome_identity(before):
        raise RuntimeError('Browser warm-up changed fixture identities')
    result = f.observe_chrome('evolve-synthetic')
    if not isinstance(result, dict) or 'error' in result:
        raise RuntimeError('Browser evolution failed: ' + repr(result))
    if not isinstance(result.get('expected_urls'), list):
        raise RuntimeError('Fixture mutation did not report its exact intended tab URLs')
    after = settled_chrome(expected_urls=result['expected_urls'])
    first, second = chrome_identity(before), chrome_identity(after)
    if (len(first) != 7 or len(second) != 7
            or sum(len(w['tabs']) for w in first) != 42
            or sum(len(w['tabs']) for w in second) != 42
            or [(w['id'], w['groups']) for w in first] != [(w['id'], w['groups']) for w in second]):
        raise RuntimeError('Evolution changed native window/group identities or fixture counts')
    before_tabs = {t[0] for w in first for t in w['tabs']}
    after_tabs = {t[0] for w in second for t in w['tabs']}
    if len(before_tabs - after_tabs) != 1 or len(after_tabs - before_tabs) != 1 or first == second:
        raise RuntimeError('Evolution did not produce the required measured browsing changes')
    return {'before': before, 'after': after, 'warm': warm, 'reply': result,
            'measured': {'windows': 7, 'tabs': 42, 'tabs_replaced': 1,
                         'native_window_and_group_ids_preserved': True}}


def content_items(snapshot):
    """Content keys retain multiplicity; process IDs/timestamps never identify intent."""
    items = []
    for terminal in snapshot.get('terminals', []):
        items.append(('terminals', {'session': terminal['session']}, terminal.get('placement')))
    for key, fields in (
        ('file_manager', ('locations', 'active_tab')),
        ('vscode', ('window_key', 'folders', 'editor_uris', 'dirty_count', 'profile', 'workspace_file')),
    ):
        for window in snapshot.get(key, {}).get('windows', []):
            items.append((key, {field: window.get(field) for field in fields}, window.get('placement')))
    for app, record in sorted(snapshot.get('social_apps', {}).items()):
        items.append(('social_apps', {'app': app, 'mode': record['mode'], 'running': record['running']}, None))
        for placement in record.get('windows', []):
            items.append(('social_apps', {'app': app}, placement))
    for profile in snapshot.get('browsers', {}).get('google_chrome', {}).get('profiles', []):
        for window in profile['windows']:
            group_positions = {group['id']: index for index, group in enumerate(window.get('groups', []))}
            content = {
                'profile': profile['profile'], 'type': window.get('type'),
                'tabs': [{key: tab.get(key) for key in ('url', 'pinned', 'active')} |
                         {'group': group_positions.get(tab.get('group'))} for tab in window['tabs']],
                'groups': [{key: group.get(key) for key in ('title', 'color', 'collapsed')}
                           for group in window.get('groups', [])],
            }
            monitor = window.get('monitor') or {}
            placement = {'workspace': window.get('workspace_index'), 'workspace_name': window.get('workspace'),
                         'monitor': monitor.get('index'), 'monitor_identity': monitor,
                         'state': window.get('state'), 'geometry': window.get('geometry')}
            items.append(('browsers', content, placement))
    return items


def tmux_intent(snapshot):
    return sorted((s['name'], w['index'], w['name'], p['index'], p['cwd'],
                   p.get('codex', {}).get('session_id') if p.get('codex') else None,
                   p.get('label'))
                  for s in snapshot.get('sessions', []) for w in s['windows'] for p in w['panes'])


def differences(expected, actual):
    from workspace_state.provider_results import placement_matches
    failures = []
    remaining = list(content_items(actual))
    for category, content, placement in content_items(expected):
        index = next((i for i, item in enumerate(remaining) if item[:2] == (category, content)
                      and (placement is None and item[2] is None or placement is not None
                           and item[2] is not None and placement_matches(item[2], placement, tolerance=3)
                           and all(item[2].get('monitor_identity', {}).get(key)
                                   == placement.get('monitor_identity', {}).get(key)
                                   for key in ('connector', 'edid_hash')))), None)
        if index is None:
            failures.append({'category': category, 'reason': 'content/placement missing', 'expected': [content, placement]})
        else:
            remaining.pop(index)
    failures.extend({'category': category, 'reason': 'unexpected or duplicate item', 'actual': [content, placement]}
                    for category, content, placement in remaining)
    if tmux_intent(expected) != tmux_intent(actual):
        failures.append({'category': 'terminals', 'reason': 'tmux window/pane/CWD/UUID/name intent differs'})
    if expected.get('desktop', {}).get('workspace_names') != actual.get('desktop', {}).get('workspace_names'):
        failures.append({'category': 'desktop', 'reason': 'workspace names/order differ'})
    return failures


def capture():
    from workspace_state import cli, storage
    value = cli._capture_all()
    storage.validate(value)
    problems = cli._terminal_problems(value) + cli._browser_problems(value)
    for key, errors in value.get('capture_errors', {}).items():
        if errors:
            problems.append(key + ': ' + repr(errors))
    if problems:
        raise RuntimeError('Incomplete independent runtime capture: ' + '; '.join(problems))
    return value


def stale_catalog_probe(directory, catalog, expectation):
    """Exercise the ungrouped no-duplicate guard before any manual checkpoint."""
    from workspace_state import browser
    path = directory / 'stale-catalog-probe.json'
    if expectation == 'browser-retention-regression':
        receipt = {'skipped': True, 'reason': 'Old negative release predates the whole-catalog identity guard'}
        write(path, receipt)
        return receipt
    request = copy.deepcopy(catalog)
    if not any(not window.get('groups') for profile in request['profiles'] for window in profile['windows']):
        raise RuntimeError('Whole-catalog probe requires existing ungrouped Chrome originals')
    # The provider stops on the first refused window. Exercise an ungrouped
    # original first, while still supplying every saved recipe to its planner.
    for profile in request['profiles']:
        profile['windows'].sort(key=lambda window: bool(window.get('groups')))
    before = chrome_identity(f.observe_chrome())
    error = None
    results = []
    prefix = 'catalog-fault-injection-' + directory.name
    try:
        results = browser.restore_browser(request, place=False, restore_token_prefix=prefix)
    except browser.BrowserUnavailable as failure:
        error = str(failure)
    after = chrome_identity(f.observe_chrome())
    messages = [result.message for result in results]
    refused = bool(error or any(not result.success for result in results))
    identity_refusal = 'original chrome window identity is unresolved' in (error or ' '.join(messages)).lower()
    receipt = {'kind': 'controlled stale whole-catalog restore', 'skipped': False,
               'restore_token_prefix': prefix, 'error': error, 'messages': messages,
               'refused': refused, 'ungrouped_identity_refusal': identity_refusal,
               'browser_unchanged': before == after, 'before': before, 'after': after}
    write(path, receipt)
    if before != after:
        raise RuntimeError('Stale whole-catalog restore mutated browser windows/tabs/groups')
    if not refused or not identity_refusal:
        raise RuntimeError('Stale whole-catalog restore did not exercise the ungrouped identity refusal')
    return receipt


def prepare(args):
    from workspace_state import browser, cli, operations, storage
    from workspace_state.login_status import status_path
    if (ROOT / 'active.json').exists():
        previous = run_directory()
        if not (previous / 'result.json').exists() and not args.new_run:
            raise RuntimeError('An unfinished poweroff run exists; use --new-run explicitly to retain and supersede it')
    status = read(status_path())
    context = operations.OperationContext.from_dict(status.get('operation_context'))
    if (context.mode != 'startup' or context.boot_id != boot() or not context.matches(status)
            or context.login_generation != cli._login_generation_file()):
        raise RuntimeError('A current startup context is required for the controlled failed Chrome stage')
    stages = status.get('stages')
    if (status.get('operation_state') not in {'completed', 'failed'}
            or not isinstance(stages, list) or not stages
            or any(not isinstance(stage, dict) or stage.get('state') not in {'ready', 'skipped', 'degraded', 'failed'}
                   for stage in stages)):
        raise RuntimeError('Startup must reach a terminal operation with no pending, running or waiting stages before preparation')
    if args.method not in METHODS:
        raise RuntimeError('--method is required: ' + ', '.join(METHODS))
    facts = cycle_facts()
    if args.expect == 'pass':
        require_new_agent_lock(facts)
    else:
        # Negative baseline on an older release: a block lock is the expected divergence.
        facts['logind_expected_divergence'] = logind_failures(facts['logind'])
    directory = ROOT / uuid.uuid4().hex
    directory.mkdir(parents=True, mode=0o700)
    write(ROOT / 'active.json', {'run_id': directory.name})
    original = capture()
    original_native = f.shell()
    inventory = require_fixture_inventory(original, original_native, read(f.ROOT / 'conversation-identities.json'))
    write(directory / 'validated-fixture-inventory.json', inventory)
    write(directory / 'before-fault-native.json', original_native)
    write(directory / 'before-fault.json', original)
    write(directory / 'first-evolution.json', evolve())
    stale_catalog_probe(directory, original['browsers']['google_chrome'], args.expect)
    grouped = copy.deepcopy(original['browsers']['google_chrome'])
    for profile in grouped['profiles']:
        profile['windows'] = [window for window in profile['windows'] if window.get('groups')]
    if not any(profile['windows'] for profile in grouped['profiles']):
        raise RuntimeError('Controlled failure needs existing grouped browser windows')
    before_failure = chrome_identity(f.observe_chrome())
    error = None
    results = []
    try:
        results = browser.restore_browser(grouped, place=False,
                                          restore_token_prefix='fault-injection-' + directory.name)
    except browser.BrowserUnavailable as failure:
        error = str(failure)
    messages = [result.message for result in results]
    if not error and not any(not result.success for result in results):
        raise RuntimeError('Controlled stale grouped restore unexpectedly succeeded')
    if 'group' not in (error or ' '.join(messages)).lower():
        raise RuntimeError('Fault failed for an unrelated reason: ' + repr(error or messages))
    if before_failure != chrome_identity(f.observe_chrome()):
        raise RuntimeError('Refused grouped restore mutated browser windows/tabs/groups')
    stage = next((item for item in status['stages'] if item.get('id') == 'browsers'), {})
    write(directory / 'fault-injection.json', {
        'kind': 'controlled grouped stale-recipe restore; not evidence of natural startup failure',
        'error': error, 'messages': messages, 'browser_unchanged': True,
        'prior_stage': stage,
        'operation_context': context.to_dict(),
    })
    from workspace_state.util import atomic_json
    failed = copy.deepcopy(status)
    for item in failed['stages']:
        if item.get('id') == 'browsers':
            item.update(state='failed', message='Controlled grouped stale-recipe fault injection',
                        error='Controlled grouped stale-recipe fault injection')
    atomic_json(status_path(), failed)
    status_before = status_path().read_bytes()
    log = f.run('wsctl', 'save', timeout=180)
    (directory / 'manual-save.log').write_text(log + '\n')
    manual = storage.load()
    write(directory / 'manual-baseline.json', manual)
    if status_path().read_bytes() != status_before:
        raise RuntimeError('Manual save erased the failed startup evidence')
    if args.mutate_chrome:
        # The final save never captures Chrome, so a later browsing change
        # survives only through a periodic checkpoint; opt in explicitly.
        write(directory / 'second-evolution.json', evolve())
    session = next((s for s in manual['sessions'] if s['name'].startswith('scale-') and s['windows']), None)
    if session is None:
        raise RuntimeError('No owned synthetic tmux window is available')
    window = session['windows'][0]
    target = f"={session['name']}:{window['index']}"
    name = 'daytime-' + directory.name[:8]
    f.run('tmux', 'rename-window', '-t', target, name)
    expected = capture()
    live = f.shell()
    require_fixture_inventory(expected, live, read(f.ROOT / 'conversation-identities.json'))
    conversations = {p['codex']['session_id'] for s in expected['sessions'] for w in s['windows']
                     for p in w['panes'] if p.get('codex')}
    if conversations != set(read(f.ROOT / 'conversation-identities.json')) or len(conversations) != 23:
        raise RuntimeError('Expected 23 exact synthetic conversation identities')
    if args.mutate_chrome and not any(change['category'] == 'browsers' for change in differences(manual, expected)):
        raise RuntimeError('Daytime browser changes are absent')
    if not args.mutate_chrome:
        # The final save never captures Chrome and a periodic checkpoint reads it
        # only after a verified login restore, so the manual save's recipe is the
        # oracle. With --mutate-chrome the oracle keeps the live changed state:
        # its loss shows as a difference, never hidden.
        expected['browsers'] = copy.deepcopy(manual['browsers'])
    if not any(w['name'] == name for s in expected['sessions'] for w in s['windows']):
        raise RuntimeError('Synthetic window rename was not captured')
    pids = {w['pid'] for w in live['windows']}
    pids.update(p['codex']['pid'] for s in expected['sessions'] for w in s['windows'] for p in w['panes'] if p.get('codex'))
    identities = [f.process_identity(pid) for pid in sorted(pids)]
    if any(identity is None for identity in identities):
        raise RuntimeError('A fixture process vanished before preparation')
    write(directory / 'expected.json', expected)
    write(directory / 'expected-native.json', live)
    write(directory / 'expected-chrome.json', f.observe_chrome())
    write(directory / 'before.json', {
        'run_id': directory.name, 'expect': args.expect, 'method': args.method,
        'abrupt': args.method == 'abrupt', **facts,
        'mutate_chrome': bool(args.mutate_chrome), 'boot_id': boot(), 'login': f.wayland_login(),
        'login_generation': context.login_generation, 'prepared_at': time.time(),
        'installed_release': args.installed_release, 'process_identities': identities,
        'canonical_digest': digest(storage.load()), 'expected_digest': digest(expected),
        'manual_baseline_digest': digest(manual),
        'native_inventory': native_inventory(live), 'synthetic_conversation_ids': sorted(conversations),
        'limitations': LIMITS,
    })
    print(json.dumps({'prepared': True, 'run_directory': str(directory), 'expect': args.expect,
                      'method': args.method,
                      'next': (f'Start watch (it runs {DEFAULT_WATCH_TIMEOUT / 60:.0f} minutes by default), wait more than five minutes for a '
                               'periodic checkpoint, then force power-off (systemctl poweroff --force or QMP quit)'
                               if args.method == 'abrupt' else
                               'Start watch, then power off with: ' + args.method)}))


def shutdown_files(runtime=True):
    """Names of any retired shutdown-transaction files currently present.

    The runtime directory is a fresh tmpfs after boot; only judge it live.
    """
    from workspace_state.login_status import runtime_root
    from workspace_state.util import data_home
    roots = ((runtime_root(),) if runtime else ()) + (data_home(),)
    return sorted(str(path) for root in roots for path in root.glob('shutdown-*.json'))


def watch(args):
    from workspace_state.login_status import status_path
    from workspace_state.storage import path_for
    directory = run_directory()
    before = read(directory / 'before.json')
    if boot() != before['boot_id']:
        raise RuntimeError('Watch must run before the prepared power-off')
    paths = {'status': status_path(), 'canonical': path_for()}
    last = {}
    sequence = max([int(path.name.split('-')[1]) for path in directory.glob('watch-*-status.json')] or [0])
    write(directory / f'watch-start-{time.time_ns()}.json', {'started_at': time.time(), 'boot_id': boot()})
    # Shutdown is not a transaction: no new shutdown-*.json file may appear.
    # Files an older coordinator left behind are recorded at preparation.
    baseline = set(before.get('shutdown_files') or [])
    seen_files = set()
    write(directory / 'watch-shutdown-files.json', [])
    failure = directory / 'failure-watch.json'
    if failure.exists():
        failure.replace(directory / f'superseded-failure-watch-{time.time_ns()}.json')
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        for name, path in paths.items():
            try:
                value = read(path)
            except (OSError, ValueError):
                continue
            fingerprint = digest(value)
            if last.get(name) == fingerprint:
                continue
            last[name] = fingerprint
            sequence += 1
            if name == 'status':
                write(directory / f'watch-{sequence:06}-status.json', value)
            else:
                write(directory / 'shutdown-canonical.json', value)
                write(directory / 'canonical-publications' / (fingerprint + '.json'), value)
            write(directory / 'watch-progress.json', {'sequence': sequence, 'last_kind': name,
                                                      'observed_at': time.time(), 'boot_id': boot()})
        try:
            current = set(shutdown_files()) - baseline
        except OSError:
            current = set()
        if not current <= seen_files:
            seen_files |= current
            write(directory / 'watch-shutdown-files.json', sorted(seen_files))
        time.sleep(.2)
    raise RuntimeError('Watch expired without VM exit; no power-off success is claimed')


def startup_failures(status, before, snapshot):
    problems = []
    context = status.get('operation_context', {})
    if (status.get('mode') != 'startup' or context.get('mode') != 'startup'
            or status.get('operation_id') != context.get('operation_id') or context.get('boot_id') != boot()
            or (context.get('boot_id'), context.get('login_generation')) ==
               (before.get('boot_id'), before['login_generation'])
            or status.get('session_id') != context.get('login_generation')
            or datetime.fromisoformat(status['started_at']).timestamp() < before['prepared_at']):
        problems.append('Startup status is not from the new boot/login')
    if status.get('operation_state') != 'completed':
        problems.append('Startup operation did not complete')
    required = {'gnome', 'displays', 'tmux', 'terminals', 'codex', 'browsers', 'social-apps',
                'file-manager', 'vscode', 'workspace', *(stage for stage, _label, _unit in f.SYNTHETIC_DRIVES),
                'warmup', 'login-finalization'}
    stages = {stage['id']: stage for stage in status.get('stages', [])}
    if not required.issubset(stages):
        problems.append('Required startup stages are missing')
    for name, stage in stages.items():
        if stage.get('state') != ('skipped' if name == 'tmux' else 'ready'):
            problems.append(f"Startup stage {name} is {stage.get('state')}")
    counts = {'browsers': sum(len(p['windows']) for p in snapshot['browsers']['google_chrome']['profiles']),
              'social-apps': sum(len(app.get('windows', [])) for app in snapshot.get('social_apps', {}).values()),
              'file-manager': len(snapshot.get('file_manager', {}).get('windows', [])),
              'vscode': len(snapshot.get('vscode', {}).get('windows', []))}
    for category, count in counts.items():
        receipts = stages.get(category, {}).get('provider_results', [])
        if len(receipts) != count or any(not result.get('success') or any(
                result.get(phase, {}).get('state') != 'verified' for phase in ('identity', 'placement'))
                for result in receipts):
            problems.append('Missing or unsuccessful startup provider receipts: ' + category)
        for result in receipts:
            content = result.get('content', {})
            if (content.get('state') != 'verified' and not (
                    category == 'social-apps' and content.get('state') == 'skipped'
                    and content.get('detail') == 'App content recovery is owned by the application')):
                problems.append('Unverified startup provider content: ' + category)
    return problems


def native_browser_identity_failures(chrome):
    original = read(f.ROOT / 'chrome-login-original.json')
    launch, observation = read(f.ROOT / 'chrome-launch.json'), read(f.ROOT / 'chrome-observation-launch.json')
    if observation.get('baseline_valid') is not True:
        return ['Native-ID baseline was not freshly validated for this browser launch']
    if launch['generation'] != observation['generation'] or f.process_identity(launch['pid']) != observation['process']:
        return ['Native-ID baseline belongs to another browser launch']
    if chrome_identity(original) != chrome_identity(chrome):
        return ['Restoration changed native browser window/tab/group IDs or contents']
    return []


def current_boot_evidence():
    started = next(int(line.split()[1]) for line in Path('/proc/stat').read_text().splitlines()
                   if line.startswith('btime '))
    return {'boot_id': boot(), 'started_at': started, 'source': '/proc/stat btime'}


def user_manager_shutdown_evidence(before, current_boot):
    unit = f'user@{os.getuid()}.service'
    # -u also includes the user's application logs. Only PID 1's records about
    # this exact service establish how the OS stopped the user manager.
    raw = f.run('sudo', '-n', 'journalctl', '--boot=' + str(before['boot_id']).replace('-', '').lower(),
                '_PID=1', 'UNIT=' + unit,
                '--output=json', '--no-pager', '--lines=2000', timeout=15)
    records = [json.loads(line) for line in raw.splitlines() if line.strip()]
    failures = []
    previous = str(before['boot_id']).replace('-', '').lower()
    if not records or any(str(item.get('_BOOT_ID', '')).replace('-', '').lower() != previous
                          for item in records):
        failures.append('Previous-boot user-manager journal does not match the prepared boot')
    if any(item.get('_PID') == '1' and item.get('UNIT') == unit and
           int(item['__REALTIME_TIMESTAMP']) / 1e6 >= current_boot['started_at'] for item in records):
        failures.append('Previous-boot user-manager journal overlaps the current boot boundary')
    selected = [item for item in records if item.get('_PID') == '1' and item.get('UNIT') == unit
                and before['prepared_at'] <= int(item['__REALTIME_TIMESTAMP']) / 1e6 < current_boot['started_at']]
    stopped = [item for item in selected if item.get('JOB_TYPE') == 'stop' and item.get('JOB_RESULT') == 'done']
    if not stopped:
        failures.append('No successful user-manager stop job was observed after preparation')
    bad = []
    for item in selected:
        message = str(item.get('MESSAGE', '')).lower()
        if ((item.get('UNIT_RESULT') not in (None, 'success'))
                or (item.get('JOB_RESULT') not in (None, 'done'))
                or (item.get('EXIT_CODE') is not None and
                    (item['EXIT_CODE'] != 'exited' or str(item.get('EXIT_STATUS')) != '0'))
                or any(term in message for term in ('timed out', 'timeout', 'failed with result', 'sigkill'))
                or ('main process exited' in message and 'code=exited, status=0/' not in message)):
            bad.append(item)
    if bad:
        failures.append('The OS user manager timed out, failed, or terminated by signal during shutdown')
    if selected and stopped and any(int(item['__REALTIME_TIMESTAMP']) >
                                   int(stopped[-1]['__REALTIME_TIMESTAMP']) and
                                   item.get('JOB_TYPE') == 'start' for item in selected):
        failures.append('The user manager restarted after the observed stop')
    fields = ('_BOOT_ID', '_PID', 'UNIT', '__REALTIME_TIMESTAMP', 'MESSAGE', 'MESSAGE_ID',
              'JOB_TYPE', 'JOB_RESULT', 'UNIT_RESULT', 'EXIT_CODE', 'EXIT_STATUS', 'INVOCATION_ID')
    return {'verified': not failures, 'failures': failures, 'unit': unit,
            'previous_boot_id': before['boot_id'], 'current_boot': current_boot,
            'journal_record_count': len(records), 'matching_shutdown_records': len(selected),
            'records': [{key: item[key] for key in fields if key in item} for item in records],
            'failure_records': [{key: item[key] for key in fields if key in item} for item in bad]}


def qmp_exit_evidence(directory, before, current_boot):
    receipt = read(directory / 'qmp-exit.json')
    failures = []
    if (receipt.get('vm_name') != 'wsctl-ubuntu-validation'
            or receipt.get('run_id') != before.get('run_id') or not before.get('run_id')
            or receipt.get('previous_boot_id') != before['boot_id']):
        failures.append('Host QMP exit does not match the VM, run and prepared boot')
    if receipt.get('qmp_eof') is not True:
        failures.append('Host did not observe QMP EOF')
    if not isinstance(receipt.get('systemd_state'), str) or not receipt['systemd_state'].strip():
        failures.append('Host QMP receipt lacks the observed systemd state')
    observed = datetime.fromisoformat(receipt['observed_at'])
    if observed.utcoffset() is None or observed.utcoffset().total_seconds() != 0:
        failures.append('Host observation time must carry an explicit UTC timezone')
    shutdowns = [event for event in receipt.get('events', []) if event.get('event') == 'SHUTDOWN']
    if len(shutdowns) != 1:
        failures.append('Host must observe exactly one guest SHUTDOWN event')
    event_time = None
    for event in shutdowns:
        data = event.get('data', {})
        if is_abrupt(before) and data.get('reason') == 'host-qmp-quit' and data.get('guest') is False:
            pass  # an abrupt cycle may end by a deliberate host quit
        elif data.get('guest') is not True or data.get('reason') != 'guest-shutdown':
            failures.append('QMP exit was not a guest-initiated shutdown')
        stamp = event.get('timestamp', {})
        seconds, micros = stamp.get('seconds'), stamp.get('microseconds')
        if type(seconds) is not int or type(micros) is not int or seconds < 0 or not 0 <= micros < 1000000:
            failures.append('QMP SHUTDOWN has no valid actual event timestamp')
            continue
        event_time = seconds + micros / 1e6
        if not before['prepared_at'] <= event_time < current_boot['started_at']:
            failures.append('QMP SHUTDOWN is outside the prepared old boot and current boot boundary')
        if observed.timestamp() < event_time:
            failures.append('Host observation precedes its QMP SHUTDOWN event')
    return {'verified': not failures, 'failures': failures, 'shutdown_at': event_time,
            'current_boot': current_boot, 'receipt': receipt}


def _message(item):
    value = item.get('MESSAGE', '')
    return value if isinstance(value, str) else ''


def _monotonic(item):
    return int(item['__MONOTONIC_TIMESTAMP']) / 1e6


def _realtime(item):
    return int(item.get('_SOURCE_REALTIME_TIMESTAMP', item['__REALTIME_TIMESTAMP'])) / 1e6


def _in_boot(before, records):
    previous = str(before['boot_id']).replace('-', '').lower()
    return [item for item in records if str(item.get('_BOOT_ID', '')).replace('-', '').lower() == previous]


def _previous_boot(before, current_boot, records):
    return [item for item in _in_boot(before, records)
            if before['prepared_at'] <= _realtime(item) < current_boot['started_at']]


def is_orderly_record(item):
    """systemd-logind's powering-down line or PID 1's shutdown/poweroff target."""
    message = _message(item)
    if item.get('_PID') == '1' and PID1_ORDERLY.search(message):
        return True
    return ((item.get('_SYSTEMD_UNIT') == LOGIND_UNIT or item.get('_COMM') == 'systemd-logind')
            and bool(LOGIND_ORDERLY.search(message)))


def final_save_failures(before, current_boot, agent_records, stop_records, system_records=(), *, abrupt):
    """Judge the bounded final save from the prepared boot's journal records.

    ``agent_records`` are every record of the session agent unit in that boot,
    ``stop_records`` the user manager's ``Stopping ...`` lines and
    ``system_records`` PID 1's orderly-shutdown lines. All are journal JSON
    objects. The journal is positive evidence: an empty boot proves nothing.
    """
    boot_records = _in_boot(before, agent_records)
    agent = sorted(_previous_boot(before, current_boot, agent_records), key=_monotonic)
    stops = sorted((item for item in _previous_boot(before, current_boot, stop_records)
                    if APP_STOP.match(_message(item))), key=_monotonic)
    orderly = [item for item in _previous_boot(before, current_boot, system_records)
               if is_orderly_record(item)]
    failures = []
    started = [(item, FINAL_STARTED.match(_message(item))) for item in agent]
    started = [(item, match) for item, match in started if match]
    finished = [(item, FINAL_FINISHED.match(_message(item))) for item in agent]
    finished = [(item, match) for item, match in finished if match]
    deadline = [(item, FINAL_DEADLINE.match(_message(item))) for item in agent]
    deadline = [(item, match) for item, match in deadline if match]
    released = [item for item in agent if _message(item).startswith(LOCK_RELEASED)]
    result = {'abrupt': bool(abrupt), 'method': before.get('method'), 'started': len(started),
              'finished': len(finished), 'stopped_at_deadline': len(deadline), 'agent_records': len(agent),
              'agent_boot_records': len(boot_records), 'orderly_shutdown_records': len(orderly),
              'first_application_stop': _message(stops[0]) if stops else None}
    if not boot_records:
        failures.append('The prepared boot has no session-agent journal records; it was not observed')
    if any(_message(item).startswith(GNOME_CANCEL) for item in agent):
        failures.append('GNOME CancelEndSession was logged; shutdown must never be cancelled')
    if abrupt:
        if started or finished or deadline:
            failures.append('An abrupt power-off must not run a final save')
        if orderly:
            failures.append('Orderly systemd shutdown lines were logged; the power-off was not abrupt')
        result.update(failures=failures, verified=not failures)
        return result
    if not orderly:
        failures.append('No orderly shutdown lines were logged by systemd-logind or PID 1')
    if len(started) != 1:
        failures.append(f'Expected exactly one final save start, observed {len(started)}')
    if len(finished) + len(deadline) != 1:
        failures.append(f'Expected exactly one final save end, observed {len(finished) + len(deadline)}')
    if deadline:
        failures.append('Final save was stopped at its deadline; an unforced cycle must finish')
    if finished and int(finished[0][1].group(1)) != 0:
        failures.append('Final save finished with a non-zero exit status')
    method = before.get('method')
    if method == 'gnome-menu' and not any(_message(item).startswith(GNOME_END_SESSION) for item in agent):
        failures.append('The GNOME menu method logged no GNOME EndSession')
    if method in ('systemctl-poweroff', 'sudo-shutdown') and started \
            and started[0][1].group(1) != 'prepare-for-shutdown':
        failures.append(f'Method {method} must start the final save by prepare-for-shutdown')
    end = (finished or deadline or [(None, None)])[0]
    if started:
        budget = float(started[0][1].group(2))
        result.update(trigger=started[0][1].group(1), budget=budget, started_at=_realtime(started[0][0]))
        delay = (before.get('logind') or {}).get('inhibit_delay_max_usec')
        if delay is None:
            failures.append('Preparation recorded no logind InhibitDelayMaxUSec')
        else:
            wanted = expected_budget(delay / 1e6)
            result['expected_budget'] = wanted
            if abs(budget - wanted) > BUDGET_TOLERANCE:
                failures.append(f'Logged budget {budget} differs from the expected {wanted}')
    if started and end[0] is not None:
        elapsed = float(end[1].group(2 if finished else 1))
        measured = _monotonic(end[0]) - _monotonic(started[0][0])
        result.update(elapsed=elapsed, measured=measured)
        if measured < 0:
            failures.append('Final save ended before it started')
        if abs(elapsed - measured) > ELAPSED_SLACK:
            failures.append('Logged elapsed time disagrees with the journal timestamps')
        if elapsed > budget + ELAPSED_SLACK or measured > budget + ELAPSED_SLACK:
            failures.append('Final save elapsed time exceeded its budget')
        if not any(_monotonic(item) >= _monotonic(end[0]) for item in released):
            failures.append('The logind delay lock was not released after the final save')
    if not stops:
        failures.append('No application unit stop was observed after preparation')
    elif end[0] is not None and _monotonic(end[0]) >= _monotonic(stops[0]):
        failures.append('Final save finished after the first application unit was stopped')
    result.update(failures=failures, verified=not failures)
    return result


def journal_records(boot_id, *filters, grep=None):
    """Records of one boot, addressed by its exact ID rather than a relative offset."""
    command = ['sudo', '-n', 'journalctl', '--boot=' + str(boot_id).replace('-', '').lower(),
               '--output=json', '--no-pager', '--lines=20000']
    if grep:
        command.append('--grep=' + grep)
    try:
        raw = f.run(*command, *filters, timeout=30)
    except subprocess.CalledProcessError as error:
        # journalctl exits 1 with no output when --grep matches nothing; that is
        # an empty result (an abrupt cycle has no orderly shutdown lines).
        if (error.returncode == 1 and grep and not (error.stdout or '').strip()
                and not (error.stderr or '').strip()):
            return []
        raise
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def final_save_evidence(before, current_boot):
    uid = '_UID=' + str(os.getuid())
    agent = journal_records(before['boot_id'], uid, '_SYSTEMD_USER_UNIT=' + AGENT_UNIT, '+',
                            uid, 'USER_UNIT=' + AGENT_UNIT)
    stops = journal_records(before['boot_id'], uid, '_COMM=systemd', grep=APP_STOP_PATTERN)
    system = (journal_records(before['boot_id'], '_PID=1', grep=PID1_ORDERLY_PATTERN)
              + journal_records(before['boot_id'], '_SYSTEMD_UNIT=' + LOGIND_UNIT, grep=LOGIND_ORDERLY_PATTERN))
    return final_save_failures(before, current_boot, agent, stops, system, abrupt=is_abrupt(before))


def method_evidence(before, current_boot, agent_records, sudo_records=None):
    """Record the previous boot's shutdown signals against the declared method.

    Informational only: it never affects PASS or FAIL, because the real order of
    signals on the guest is not yet verified. ``conclusion`` is a preliminary
    ``consistent``, ``unknown`` or ``inconsistent``. ``sudo_records`` is ``None``
    when the sudo journal could not be read.
    """
    method = before.get('method')
    agent = sorted(_previous_boot(before, current_boot, agent_records), key=_monotonic)
    sequence = []
    for item in agent:
        message = _message(item)
        if match := GNOME_SESSION_SIGNAL.match(message):
            sequence.append('GNOME ' + match.group(1))
        elif match := LOGIND_PREPARE.match(message):
            sequence.append(f'logind PrepareForShutdown({match.group(1)})')
        elif match := FINAL_TRIGGER.match(message):
            sequence.append('trigger=' + match.group(1))
    sudo_shutdown = None
    if method == 'sudo-shutdown' and sudo_records is not None:
        sudo_shutdown = any('shutdown' in _message(item).partition('COMMAND=')[2].lower()
                            for item in _previous_boot(before, current_boot, sudo_records)
                            if 'COMMAND=' in _message(item))
    menu = any(entry.startswith('GNOME ') for entry in sequence)
    if not agent or method not in METHODS:
        conclusion = 'unknown'
    elif method == 'gnome-menu':
        conclusion = 'consistent' if 'GNOME QueryEndSession' in sequence else 'inconsistent'
    elif method == 'systemctl-poweroff':
        conclusion = 'inconsistent' if menu else 'consistent'
    elif method == 'sudo-shutdown':
        conclusion = ('inconsistent' if menu or sudo_shutdown is False else
                      'unknown' if sudo_shutdown is None else 'consistent')
    else:
        conclusion = ('inconsistent' if any(entry.startswith('trigger=') or entry == 'logind PrepareForShutdown(true)'
                                            for entry in sequence) else 'consistent')
    return {'informational': True, 'method': method, 'sequence': sequence,
            'sudo_shutdown_command': sudo_shutdown, 'agent_records': len(agent), 'conclusion': conclusion}


def method_evidence_probe(before, current_boot):
    """Journal-backed ``method_evidence``; an unreadable journal gives ``unknown``, never a failure."""
    try:
        uid = '_UID=' + str(os.getuid())
        agent = journal_records(before['boot_id'], uid, '_SYSTEMD_USER_UNIT=' + AGENT_UNIT, '+',
                                uid, 'USER_UNIT=' + AGENT_UNIT)
        sudo = None
        if before.get('method') == 'sudo-shutdown':
            try:
                sudo = journal_records(before['boot_id'], '_COMM=sudo', grep='COMMAND=')
            except Exception:
                sudo = None
        return method_evidence(before, current_boot, agent, sudo)
    except Exception as error:
        return {'informational': True, 'method': before.get('method'), 'sequence': [],
                'sudo_shutdown_command': None, 'conclusion': 'unknown',
                'error': type(error).__name__ + ': ' + str(error)}


def periodic_checkpoint_failures(before, shutdown_at, records):
    """An abrupt cycle restores the last periodic save: it must be recent."""
    runs = sorted((item for item in _in_boot(before, records)
                   if CHECKPOINT_RUN.match(_message(item)) and _realtime(item) >= before['prepared_at']),
                  key=_realtime)
    if shutdown_at is None:
        return ['No verified power-off time to bound the periodic checkpoint age']
    runs = [item for item in runs if _realtime(item) <= shutdown_at]
    if not runs:
        return ['No periodic checkpoint run (saved or unchanged) was logged after preparation']
    age = shutdown_at - _realtime(runs[-1])
    if age > PERIODIC_MAX_AGE:
        return [f'The last periodic checkpoint ran {age:.0f} s before the power-off, over {PERIODIC_MAX_AGE:.0f} s']
    return []


def periodic_checkpoint_evidence(before, shutdown_at):
    uid = '_UID=' + str(os.getuid())
    records = journal_records(before['boot_id'], uid, '_SYSTEMD_USER_UNIT=' + CHECKPOINT_UNIT, '+',
                              uid, 'USER_UNIT=' + CHECKPOINT_UNIT)
    return periodic_checkpoint_failures(before, shutdown_at, records)


def shutdown_files_failures(directory, before=None):
    """No new shutdown-*.json may be seen by the watcher or remain in durable state."""
    baseline = set((before or {}).get('shutdown_files') or [])
    failures = []
    try:
        watched = [name for name in read(directory / 'watch-shutdown-files.json') if name not in baseline]
    except (OSError, ValueError):
        return ['The watcher recorded no shutdown-file observation']
    if watched:
        failures.append('Retired shutdown-*.json files were observed during the cycle: ' + ', '.join(watched))
    # The runtime directory is a fresh tmpfs after boot; only durable data counts here.
    remaining = [name for name in shutdown_files(runtime=False) if name not in baseline]
    if remaining:
        failures.append('Retired shutdown-*.json files remain: ' + ', '.join(remaining))
    return failures


def _timestamp(value):
    stamp = datetime.fromisoformat(value)
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()


def snapshot_source_failures(before, snapshot, final_save, shutdown_at, current_boot=None):
    """Check the snapshot the new login restored from (not the live canonical).

    A clean cycle must restore the final save, created after it started and
    before the new boot. An abrupt cycle restores a periodic or manual
    snapshot written before the power-off.
    """
    failures = []
    record = (snapshot.get('category_provenance') or {}).get('terminals') or {}
    try:
        created = _timestamp(snapshot['created_at'])
    except (KeyError, TypeError, ValueError):
        return ['Snapshot has no valid created_at']
    if is_abrupt(before):
        if record.get('source') not in ABRUPT_SOURCES:
            failures.append('Abrupt cycle must restore an auto-save or manual-save snapshot, '
                            f"not {record.get('source')!r}")
        if shutdown_at is None:
            failures.append('Abrupt cycle has no verified power-off time to bound the snapshot')
        elif created >= shutdown_at:
            failures.append('Snapshot was created at or after the power-off')
        return failures
    if record.get('source') != 'final-save':
        failures.append(f"Terminals provenance source is {record.get('source')!r}, expected 'final-save'")
    started = final_save.get('started_at') if isinstance(final_save, dict) else None
    if started is None:
        failures.append('No final save start time to bound snapshot creation')
    elif created < started - TIME_SLACK:
        failures.append('Snapshot was created before the final save was requested')
    if current_boot is not None and created >= current_boot['started_at']:
        failures.append('Snapshot was created after the new boot started')
    return failures


def find_snapshot(created_at, candidates):
    """The first candidate snapshot with exactly the restored snapshot's created_at."""
    for candidate in candidates:
        if isinstance(candidate, dict) and candidate.get('created_at') == created_at:
            return candidate
    raise RuntimeError('The snapshot named by the status document was not found: ' + repr(created_at))


def restored_snapshot():
    """The snapshot the new login restored from, named by its status document.

    The first periodic checkpoint after login rewrites the canonical file, so
    the status document's ``restored_snapshot`` (a ``created_at``) selects among
    the canonical file and the retained history generations.
    """
    from workspace_state import checkpoint, storage
    from workspace_state.login_status import status_path
    created_at = read(status_path()).get('restored_snapshot')
    if not created_at:
        raise RuntimeError('The new login recorded no restored snapshot')
    candidates = [storage.load()]
    try:
        candidates.extend(snapshot for _name, snapshot in checkpoint.history_generations())
    except (OSError, ValueError):
        pass  # history is optional: the canonical file may still be the restored one
    return find_snapshot(created_at, candidates)


def verify(args):
    from workspace_state import storage
    from workspace_state.login_status import status_path
    directory = run_directory()
    before = read(directory / 'before.json')
    expected = read(directory / 'expected.json')
    if boot() == before['boot_id']:
        raise RuntimeError('A real VM power-off and boot is required; same-boot login is insufficient')
    if digest(expected) != before['expected_digest']:
        raise RuntimeError('Independent expected state was modified')
    if args.installed_release != before['installed_release']:
        raise RuntimeError('Installed release changed within this power-off cycle')
    # The snapshot the new login restored from: the live canonical file is
    # rewritten by the first periodic checkpoint after login.
    archived = restored_snapshot()
    baseline = read(directory / 'manual-baseline.json')
    if digest(baseline) != before['manual_baseline_digest']:
        raise RuntimeError('Manual baseline evidence was modified')
    # This snapshot evidence does not depend on Chrome becoming available
    # again after boot (for example, it may display a native Restore pages gate).
    checks = {'shutdown_canonical': differences(expected, archived)}
    browser_regression = any(item.get('category') == 'browsers' for item in checks['shutdown_canonical'])
    archived_browser = [item for item in content_items(archived) if item[0] == 'browsers']
    baseline_browser = [item for item in content_items(baseline) if item[0] == 'browsers']
    reproduced = browser_regression and archived_browser == baseline_browser
    observations = {}

    def observe(name, function, *, artifact=None):
        try:
            value = function()
            if value is None:
                raise RuntimeError('Verification probe returned no evidence')
            if artifact:
                write(directory / artifact, value)
        except Exception as error:
            failure = {'reason': 'verification observation unavailable',
                       'error_type': type(error).__name__, 'error': str(error)}
            checks[name] = [failure]
            observations[name] = {'state': 'unavailable', **failure}
            write(directory / ('unavailable-' + name + '.json'), failure)
            return None
        observations[name] = {'state': 'observed'}
        return value

    boot_boundary = observe('boot_start', current_boot_evidence, artifact='verified-boot-start.json')
    verified = {}
    probes = [('os_shutdown', lambda: user_manager_shutdown_evidence(before, boot_boundary)),
              ('final_save', lambda: final_save_evidence(before, boot_boundary)),
              ('host_qmp_exit', lambda: qmp_exit_evidence(directory, before, boot_boundary))]
    if is_abrupt(before):
        # A forced power-off runs no orderly user-manager stop to judge.
        probes = probes[1:]
    for name, function in probes:
        value = observe(name, function, artifact='verified-' + name + '.json')
        if value is not None:
            verified[name] = value
            checks[name] = value['failures']
            if value.get('verified') is not True and not checks[name]:
                checks[name] = ['Shutdown evidence was not verified']
    result = observe('shutdown_files', lambda: shutdown_files_failures(directory, before) or [])
    if result:
        checks['shutdown_files'] = result
    qmp = verified.get('host_qmp_exit') or {}
    result = observe('snapshot_source', lambda: snapshot_source_failures(
        before, archived, verified.get('final_save'), qmp.get('shutdown_at'), boot_boundary) or [])
    if result:
        checks['snapshot_source'] = result
    if is_abrupt(before):
        result = observe('periodic_checkpoint', lambda: periodic_checkpoint_evidence(
            before, qmp.get('shutdown_at')))
        if result:
            checks['periodic_checkpoint'] = result
    watch_failure = directory / 'failure-watch.json'
    if watch_failure.exists():
        checks['watch'] = [read(watch_failure)]
    method_record = method_evidence_probe(before, boot_boundary) if boot_boundary is not None else None
    observe('companions', f.verify_running_companions, artifact='verified-companions.json')
    actual = observe('live_capture', capture, artifact='verified-live.json')
    canonical = observe('canonical_capture', storage.load, artifact='verified-canonical.json')
    status = observe('startup_status', lambda: read(status_path()), artifact='verified-status.json')
    native = observe('native_capture', f.shell, artifact='verified-native.json')
    chrome = observe('chrome_capture', f.observe_chrome, artifact='verified-chrome.json')
    if actual is not None and native is not None:
        observe('fixture_inventory', lambda: require_fixture_inventory(
            actual, native, before['synthetic_conversation_ids']), artifact='verified-fixture-inventory.json')
    for name, value in (('live', actual), ('canonical', canonical)):
        if value is not None:
            result = observe(name, lambda value=value: differences(expected, value))
            if result is not None:
                checks[name] = result
    if status is not None:
        result = observe('startup', lambda: startup_failures(status, before, expected))
        if result is not None:
            checks['startup'] = result
    if native is not None:
        result = observe('native_placement', lambda: native_placement_failures(
            read(directory / 'expected-native.json'), native))
        if result is not None:
            checks['native_placement'] = result
        result = observe('native_inventory', lambda: native_inventory(native))
        if result is not None and result != before['native_inventory']:
            checks['native_inventory'] = ['Native application inventory differs or contains duplicates']

    if chrome is not None:
        result = observe('native_browser_identity', lambda: native_browser_identity_failures(chrome))
        if result is not None:
            checks['native_browser_identity'] = result

    def processes():
        pids = {w['pid'] for w in native['windows']} if native is not None else set()
        if actual is not None:
            pids.update(p['codex']['pid'] for s in actual['sessions'] for w in s['windows']
                        for p in w['panes'] if p.get('codex'))
        identities = [f.process_identity(pid) for pid in sorted(pids)]
        if any(identity is None for identity in identities):
            raise RuntimeError('A captured process exited before verification')
        return {'boot_id': boot(), 'previous_boot_id': before['boot_id'],
                'complete': native is not None and actual is not None, 'identities': identities}

    observe('process_identities', processes, artifact='verified-process-identities.json')
    new_login = observe('login_identity', f.wayland_login)
    failures = {key: value for key, value in checks.items() if value}
    candidate_passed = not failures and before['expect'] == 'pass'
    expected_failure = before['expect'] == 'browser-retention-regression' and reproduced
    result = {'passed': candidate_passed, 'expected_failure_reproduced': expected_failure,
              'outcome': 'passed' if candidate_passed else 'expected-regression' if expected_failure else 'failed',
              'failures': failures, 'method': before.get('method'), 'method_evidence': method_record,
              'logind_expected_divergence': before.get('logind_expected_divergence'),
              # The final save keeps items that vanished during it in their categories and
              # only names them in the top-level pending index: record, never a difference.
              'restored_pending_index': archived.get('pending'),
              'final_save': verified.get('final_save'), 'new_boot_id': boot(),
              'new_login': new_login, 'before': before, 'limitations': LIMITS, 'observations': observations,
              'browser_regression_evidence': {'shutdown_browser_differs_from_expected': browser_regression,
                                              'shutdown_browser_equals_manual_baseline': archived_browser == baseline_browser},
              'installed_release': args.installed_release, 'time': time.time()}
    write(directory / 'result.json', result)
    print(json.dumps({'outcome': result['outcome'], 'passed': candidate_passed,
                      'expected_failure_reproduced': expected_failure, 'run_directory': str(directory)}))
    if not candidate_passed and not expected_failure:
        raise RuntimeError('Power-off verification failed; see result.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--disposable-guest', required=True, action='store_true')
    parser.add_argument('--expect', choices=('pass', 'browser-retention-regression'), default='pass')
    parser.add_argument('--new-run', action='store_true')
    parser.add_argument('--timeout', type=float, default=DEFAULT_WATCH_TIMEOUT,
                        help='watch only: seconds before the watcher expires (an abrupt cycle waits >5 minutes)')
    parser.add_argument('--method', choices=METHODS,
                        help='prepare only: how the guest will be powered off; verify checks it')
    parser.add_argument('--mutate-chrome', action='store_true',
                        help='prepare only: change Chrome tabs after the manual save (not captured before M8)')
    parser.add_argument('phase', choices=('prepare', 'watch', 'verify'))
    args = parser.parse_args()
    args.installed_release = guest_environment()
    try:
        globals()[args.phase](args)
    except Exception as error:
        if (ROOT / 'active.json').exists():
            write(run_directory() / ('failure-' + args.phase + '.json'),
                  {'error': type(error).__name__ + ': ' + str(error), 'time': time.time()})
        raise


if __name__ == '__main__':
    main()
