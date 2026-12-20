"""Native shared-profile Chrome lifecycle, exclusively on the private GNOME bus."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import time
import uuid
from unittest.mock import patch

from companion_smoke import (SkipCompanion, chrome, chrome_worker_evaluator,
                             seed_identical_tabs, wait_for)
from lifecycle_adapter_fixture import _require_private
from workspace_switch_fixture import bridge_systemd

WORKSPACE = 'Integration Two'
PROFILE = 'Default'


def scenario(root: Path, output: Path, call, cdp, extension_id, fixture_url, mapping) -> dict:
    from workspace_state import browser, cli, desktop, lifecycle, lifecycle_store, snapshot_view
    from workspace_state.provider_results import native_handoff_token, placement_accepted

    evaluate = chrome_worker_evaluator(cdp, extension_id)
    seed_identical_tabs(evaluate, fixture_url, mapping)
    assert len(mapping) == 2
    target_id, sibling_id = mapping.values()

    def shell_windows():
        return {row['id']: row for row in browser._shell_browser_windows(desktop.capture_shell(), 'google-chrome')}

    def capture():
        return {row['_native_id']: row for _, row in browser.browser_windows(browser.capture_browser(include_native_ids=True))}

    def signature(row):
        return {'groups': row['groups'], 'tabs': [{key: tab[key] for key in ('url', 'pinned', 'active', 'group')}
                                                  for tab in row['tabs']]}

    def placement(row):
        return {key: row[key] for key in ('workspace', 'monitor', 'state', 'geometry')}

    def runtime_identity(browser_id):
        live = browser.request_browser('capture', {'runtime_identity': True}, profile=PROFILE)
        return next(row['runtime_identity'] for row in live['windows'] if row['runtime_window_id'] == browser_id)

    call('TestControl', json.dumps({'action': 'activate', 'workspace': 1}))
    result = desktop.move_window_result(target_id, {'workspace': 1, 'monitor': 1, 'state': 'maximized',
                                                   'stage_before_handoff': True}, timeout=10)
    assert placement_accepted(result), result
    if result.get('status') != 'verified':
        token = native_handoff_token(result)
        assert token and desktop.wait_for_scoped_handoff(token, time.monotonic() + 15), result
    wait_for(lambda: shell_windows()[target_id]['workspace'] == 1 and shell_windows()[target_id]['monitor'] == 1)
    initial = capture()
    assert set(initial) == {target_id, sibling_id} and signature(initial[target_id]) == signature(initial[sibling_id])
    content = signature(initial[target_id])
    assert len(content['tabs']) == 3 and content['tabs'][0]['pinned'] and len(content['groups']) == 1
    assert all(tab['url'].startswith(fixture_url) for tab in content['tabs']), content
    sibling_browser_id = initial[sibling_id]['_browser_window_id']
    sibling_tabs = runtime_identity(sibling_browser_id)
    sibling_placement = placement(shell_windows()[sibling_id])
    target_placement = placement(shell_windows()[target_id])
    shared_pid = shell_windows()[sibling_id]['pid']
    assert shell_windows()[target_id]['pid'] == shared_pid
    names = desktop.workspace_names(shell=desktop.capture_shell())
    assert names[1] == WORKSPACE and sibling_placement['workspace'] != 1

    config_path = lifecycle_store.config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('version = 1\nenabled = true\n[workspaces.two]\nname = "Integration Two"\n')
    config = lifecycle_store.load_config()
    workspace = config.workspace('two')
    store = lifecycle_store.Store()
    controller = lifecycle.Controller(config, store)
    evidence = {'initial_native_id': target_id, 'shared_pid': shared_pid, 'sibling_id': sibling_id,
                'workspace': WORKSPACE, 'monitor': 1, 'tab_count': len(content['tabs']), 'cycles': []}

    def write_evidence():
        (output / 'chrome-lifecycle.json').write_text(json.dumps(evidence, indent=2))

    def invoke(operation, *args, **kwargs):
        with lifecycle.operation_lock():
            return operation(*args, **kwargs)

    def sibling_unchanged(observed):
        native = shell_windows()
        assert sibling_id in native and sibling_id in observed
        assert native[sibling_id]['pid'] == shared_pid and placement(native[sibling_id]) == sibling_placement
        assert observed[sibling_id]['_browser_window_id'] == sibling_browser_id
        assert runtime_identity(sibling_browser_id) == sibling_tabs
        assert signature(observed[sibling_id]) == content
        assert desktop.workspace_names(shell=desktop.capture_shell()) == names

    def marker_tabs(marker, *, closed):
        # Raw Chrome APIs are necessary here: companion capture intentionally
        # omits disposable workspace marker tabs from the returned recipes.
        return evaluate(f'''(async () => {{
            const marker = {json.dumps(marker)};
            const windows = {('(await chrome.sessions.getRecentlyClosed()).map(entry => entry.window).filter(Boolean)' if closed else 'await chrome.windows.getAll({populate: true})')};
            return windows.flatMap(window => window.tabs.filter(tab => tab.url?.startsWith(marker)).map(tab => ({{
                url: tab.url, active: tab.active, pinned: tab.pinned, groupId: tab.groupId,
                windowId: window.id, sessionId: window.sessionId
            }})));
        }})()''')

    initialized = invoke(controller.checkpoint, initialize=True, workspace_id='two')
    assert initialized['two']['state'] == 'verified', initialized
    original_id = target_id
    for repeat in range(3):
        trace = {'cycle': repeat + 1, 'original_native_id': original_id}
        evidence['cycles'].append(trace)
        write_evidence()
        parked = invoke(controller.set, 'two', 'parked')
        assert parked['desired'] == parked['observed'] == 'parked' and parked['phase'] == 'idle', parked
        assert set(shell_windows()) == {sibling_id}, shell_windows()
        sibling_unchanged(capture())
        saved, = browser.browser_windows(snapshot_view._browser_state(store.recipe(workspace, parked)))
        recipe_profile, recipe = saved
        assert recipe_profile['profile'] == PROFILE and signature(recipe) == content
        assert recipe['workspace'] == WORKSPACE and recipe['monitor']['index'] == 1
        token = f"{parked['transition']['token']}:{PROFILE}:{recipe['id']}"
        marker = f'chrome://version/#wsctl-workspace-{browser._workspace_marker(token)}'
        marked = wait_for(lambda: marker_tabs(marker, closed=True), seconds=6)
        assert len(marked) == 1 and marked[0]['active'] is False and marked[0]['pinned'] is False, marked
        assert not marker_tabs(marker, closed=False)
        digest = parked['checkpoint']
        assert invoke(controller.set, 'two', 'parked')['checkpoint'] == digest
        assert invoke(controller.checkpoint, workspace_id='two')['two']['state'] == 'skipped'
        assert invoke(controller.login)['two']['state'] == 'skipped'
        assert store.read(workspace)['checkpoint'] == digest
        assert set(shell_windows()) == {sibling_id}
        trace.update(parked_verified=True, login_and_checkpoint_fenced=True, exact_closed_marker=True)
        write_evidence()

        if repeat == 2:
            # Interrupt after Chrome has opened and verified its content, but
            # before native placement. This is a real marked Chrome window,
            # not a simulated provider recipe or native identity.
            call('TestControl', json.dumps({'action': 'activate', 'workspace': sibling_placement['workspace']}))
            with patch.object(browser, '_place_browser_window', return_value=False) as refused:
                try:
                    invoke(controller.set, 'two', 'active')
                except (OSError, RuntimeError, ValueError):
                    pass
                else:
                    raise AssertionError('injected native Chrome placement failure was not reported')
                assert refused.call_count == 1
            partial = store.read(workspace)
            assert partial['observed'] == 'partial' and partial['phase'] == 'opening'
            assert partial['checkpoint'] == digest
            escaped, = set(shell_windows()) - {sibling_id}
            before = capture()
            sibling_unchanged(before)
            assert signature(before[escaped]) == content
            escaped_browser_id = before[escaped]['_browser_window_id']
            escaped_tabs = runtime_identity(escaped_browser_id)
            claim = browser.workspace_resume_status(PROFILE, recipe, token, expected_window_id=escaped_browser_id)
            assert claim['workspace_placed'] is False
            if shell_windows()[escaped]['workspace'] == 1:
                # Chrome may itself choose the previous workspace on this
                # version. Establish the intended wrong-workspace fixture
                # using only the exact newly claimed native window.
                misplaced = desktop.move_window_result(escaped, {
                    'workspace': sibling_placement['workspace'], 'monitor': sibling_placement['monitor'],
                    'state': 'maximized', 'stage_before_handoff': True}, timeout=10)
                assert placement_accepted(misplaced), misplaced
                if misplaced.get('status') != 'verified':
                    pending_token = native_handoff_token(misplaced)
                    assert pending_token and desktop.wait_for_scoped_handoff(pending_token, time.monotonic() + 15)
            assert shell_windows()[escaped]['workspace'] != 1
            assert len(marker_tabs(marker, closed=False)) == 1
            trace.update(interrupted_placement=True, misplaced_native_id=escaped,
                         claimed_content_verified=True)
            write_evidence()

            original_request = browser.request_browser
            actions = []

            def observe_request(action, *args, **kwargs):
                actions.append(action)
                assert action not in {'restore_window', 'recreate_window'}, action
                return original_request(action, *args, **kwargs)

            with (patch.object(browser, 'request_browser', side_effect=observe_request),
                  patch.object(cli, 'request_browser', side_effect=observe_request),
                  patch.object(cli, 'ensure_browser_profiles') as launch):
                activated = invoke(controller.reconcile, 'two')
                launch.assert_not_called()
            assert 'restore_status' in actions
            assert set(shell_windows()) == {sibling_id, escaped}
            restored = capture()
            assert restored[escaped]['_browser_window_id'] == escaped_browser_id
            assert runtime_identity(escaped_browser_id) == escaped_tabs
            trace.update(resume_existing_claim=True, no_creation_request=True,
                         resume_preserved_tab_identity=True)
        else:
            activated = invoke(controller.set, 'two', 'active')
        assert activated['observed'] == 'active' and activated['phase'] == 'idle', activated
        observed = capture()
        assert len(observed) == 2
        new_id, = set(observed) - {sibling_id}
        assert new_id != original_id and signature(observed[new_id]) == content
        assert placement(shell_windows()[new_id]) == target_placement
        assert shell_windows()[new_id]['pid'] == shared_pid
        sibling_unchanged(observed)
        assert not marker_tabs(marker, closed=False) and not marker_tabs(marker, closed=True)
        assert activated['checkpoint_windows'] == {str(new_id): {'pid': shared_pid, 'workspace': 1}}
        # Reconciliation observes an intact native window after its claim has
        # been removed. A repeated activate and login must not open a duplicate.
        assert invoke(controller.set, 'two', 'active')['observed'] == 'active'
        assert invoke(controller.reconcile, 'two')['observed'] == 'active'
        assert invoke(controller.login)['two']['state'] == 'verified'
        assert set(shell_windows()) == {sibling_id, new_id}
        sibling_unchanged(capture())
        assert not marker_tabs('chrome://version/#wsctl-workspace-', closed=False)
        trace.update(restored_native_id=new_id, restored_content_and_placement=True, cleanup_verified=True,
                     repeated_activation_no_duplicate=True, sibling_preserved=True)
        write_evidence()
        original_id = new_id
        assert invoke(controller.checkpoint, workspace_id='two')['two']['state'] == 'verified'
    return evidence


def run(root: Path, output: Path, repo: Path, call) -> list[dict]:
    _require_private(root)
    sys.path.insert(0, str(repo / 'src'))
    (root / 'bin').mkdir()
    generation = root / 'runtime/workspace-state/login-generation'
    generation.parent.mkdir(mode=0o700)
    generation.write_text(uuid.uuid4().hex[:16] + '\n')
    generation.with_name('login-key').write_text(uuid.uuid4().hex[:16] + '\n')
    bridge_systemd()
    try:
        details = chrome(root, output, lifecycle_scenario=lambda *args: scenario(root, output, call, *args))
        result = {'case': 'chrome-lifecycle-native', 'passed': True, **details}
    except SkipCompanion as error:
        result = {'case': 'chrome-lifecycle-native', 'skipped': True, 'reason': str(error)}
    except Exception as error:
        import traceback
        traceback.print_exc()
        result = {'case': 'chrome-lifecycle-native', 'passed': False, 'error': f'{type(error).__name__}: {error}'}
    (output / 'chrome-lifecycle-results.json').write_text(json.dumps(result, indent=2))
    return [result]
