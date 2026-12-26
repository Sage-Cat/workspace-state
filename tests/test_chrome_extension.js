'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const session = {};
const localStorage = {};
let windows = [];
let nativeGroups = [];
let nextWindowId = 100;
let nextTabId = 1000;
let onCreate = null;
let onWindowUpdate = null;
let onRemoveTabs = null;
let onGetTab = null;
let leaseClock = 1000000;
const leaseTimers = new Map();
let nextTimerId = 0;
let failUrl = null;
const createdWindows = [];

function findWindow(id) {
    const window = windows.find(item => item.id === id);
    if (!window)
        throw new Error(`No window with id ${id}`);
    return window;
}

function findTab(id) {
    const tab = windows.flatMap(window => window.tabs).find(item => item.id === id);
    if (!tab)
        throw new Error(`No tab with id ${id}`);
    return tab;
}

function navigate(tab, url) {
    if (url === failUrl)
        throw new Error('Navigation rejected');
    Object.assign(tab, {url, status: 'complete'});
    delete tab.pendingUrl;
    return tab;
}

function chromeWindow(id, urls) {
    return {
        id, type: 'normal', incognito: false,
        tabs: urls.map((url, index) => ({
            id: nextTabId++, windowId: id, url, index, pinned: false,
            status: 'complete', active: index === 0,
        })),
    };
}

const chrome = {
    runtime: {getURL: name => `chrome-extension://test/${name}`},
    storage: {
        local: {
            get: async key => key === null ? structuredClone(localStorage) :
                (Object.hasOwn(localStorage, key) ? {[key]: structuredClone(localStorage[key])} : {}),
            set: async values => Object.assign(localStorage, structuredClone(values)),
            remove: async key => delete localStorage[key],
        },
        session: {
            get: async key => key === null ? structuredClone(session) :
                (Object.hasOwn(session, key) ? {[key]: structuredClone(session[key])} : {}),
            set: async values => Object.assign(session, structuredClone(values)),
            remove: async key => delete session[key],
            clear: async () => {
                for (const key of Object.keys(session))
                    delete session[key];
            },
        },
    },
    windows: {
        getAll: async () => structuredClone(windows),
        get: async id => {
            const window = findWindow(id);
            return structuredClone(window);
        },
        create: async data => {
            const window = {...chromeWindow(nextWindowId++, [data.url]), ...data};
            window.tabs[0].status = 'loading';
            windows.push(window);
            createdWindows.push(structuredClone(data));
            return window;
        },
        update: async (id, changes) => {
            onWindowUpdate?.(id, changes);
            return Object.assign(findWindow(id), changes);
        },
        remove: async id => {
            windows = windows.filter(window => window.id !== id);
        },
    },
    tabGroups: {
        query: async ({windowId}) => nativeGroups.filter(group => group.windowId === windowId),
        update: async (id, changes) => Object.assign(nativeGroups.find(group => group.id === id), changes),
    },
    tabs: {
        group: async ({createProperties: {windowId}, tabIds}) => {
            const id = nextTabId++;
            nativeGroups.push({id, windowId});
            tabIds.forEach(tabId => { findTab(tabId).groupId = id; });
            return id;
        },
        query: async ({windowId}) => findWindow(windowId).tabs,
        remove: async ids => {
            onRemoveTabs?.(ids);
            const removed = new Set(Array.isArray(ids) ? ids : [ids]);
            windows.forEach(window => { window.tabs = window.tabs.filter(tab => !removed.has(tab.id)); });
        },
        get: async id => { onGetTab?.(id); return structuredClone(findTab(id)); },
        update: async (id, changes) => {
            const tab = findTab(id);
            if (changes.active)
                findWindow(tab.windowId).tabs.forEach(item => { item.active = item.id === id; });
            if (Object.hasOwn(changes, 'url'))
                navigate(tab, changes.url);
            const {url, ...otherChanges} = changes;
            return Object.assign(tab, otherChanges);
        },
        create: async data => {
            const window = findWindow(data.windowId);
            const tab = {...chromeWindow(data.windowId, ['about:blank']).tabs[0],
                index: window.tabs.length, active: false};
            navigate(tab, data.url);
            Object.assign(tab, {status: 'loading', pinned: Boolean(data.pinned)});
            if (data.url.includes("identify.html?token="))
                tab.title = new URL(data.url).searchParams.get("token");
            if (data.active) {
                window.tabs.forEach(item => { item.active = false; });
                tab.active = true;
            }
            window.tabs.push(tab);
            onCreate?.(tab);
            return tab;
        },
    },
};

const workerPath = path.join(__dirname, '..', 'chrome-extension', 'service-worker.js');
const definitions = fs.readFileSync(workerPath, 'utf8').split('\nchrome.runtime.onInstalled.addListener')[0];
function loadWorker() {
    const worker = vm.createContext({
        chrome, console, URL, Date: {now: () => leaseClock}, WSCTL_BUILD_REVISION: 'test-release',
        clearTimeout: id => leaseTimers.delete(id),
        setTimeout: (callback, delay) => {
            if (delay >= 1000) {
                const id = ++nextTimerId;
                leaseTimers.set(id, () => { leaseTimers.delete(id); return callback(); });
                return id;
            }
            callback();
        },
    });
    vm.runInContext(definitions, worker, {filename: workerPath});
    return worker;
}
const context = loadWorker();

function reset() {
    for (const key of Object.keys(session))
        delete session[key];
    for (const key of Object.keys(localStorage))
        delete localStorage[key];
    windows = [];
    nativeGroups = [];
    createdWindows.length = 0;
    failUrl = null;
    onCreate = null;
    onWindowUpdate = onRemoveTabs = onGetTab = null;
    leaseClock = 1000000;
    leaseTimers.clear();
}

const TOKEN = 'a'.repeat(32);
const MARKER = `data:text/html,<title>wsctl-bootstrap-${TOKEN}</title>`;

function savedWindow(changes = {}) {
    return {
        type: 'normal', incognito: false,
        groups: [{id: 'g', title: 'Reading', color: 'blue', collapsed: true}],
        tabs: [{url: 'https://example.test/one', pinned: true},
            {url: 'https://example.test/two', group: 'g', active: true},
            {url: 'https://example.test/three', group: 'g'}],
        ...changes,
    };
}

const restore = (saved, token = TOKEN) =>
    context.dispatch({action: 'restore_window', payload: {window: saved, token}});
const finish = (changes = {}) =>
    context.dispatch({action: 'finish_window', payload: {token: TOKEN, active_index: 1, ...changes}});

async function testRestoreAnswersBeforePagesLoad() {
    reset();
    const {window_id: id} = await restore(savedWindow());
    assert.deepEqual(createdWindows, [{url: MARKER, focused: false, type: 'normal'}]);
    const [window] = windows;
    assert.equal(window.id, id);
    assert.equal(window.tabs[0].url, MARKER);
    assert.equal(window.tabs[0].active, true, 'the marker title names the window');
    assert.ok(window.tabs.every(tab => tab.status === 'loading'), 'no page was waited for');
    assert.deepEqual(window.tabs.slice(1).map(tab => [tab.url, tab.pinned]),
        savedWindow().tabs.map(tab => [tab.url, Boolean(tab.pinned)]));
    assert.deepEqual([window.tabs[2].groupId, window.tabs[3].groupId],
        [nativeGroups[0].id, nativeGroups[0].id]);
    assert.equal(nativeGroups[0].title, 'Reading');

    const [summary] = await context.listBrowserWindows();
    assert.deepEqual([...summary.tabs], savedWindow().tabs.map(tab => tab.url),
        'the marker is no part of the window');

    assert.equal((await finish()).finished, true);
    assert.deepEqual(window.tabs.map(tab => tab.url), savedWindow().tabs.map(tab => tab.url));
    assert.equal(window.tabs.find(tab => tab.active).url, 'https://example.test/two');
    assert.equal((await finish()).finished, false, 'a finished window has no marker left');
}

async function testRestoreAdoptsTheStartWindow() {
    reset();
    windows = [chromeWindow(5, [MARKER])];
    assert.equal((await restore(savedWindow())).window_id, 5);
    assert.equal(createdWindows.length, 0);
    assert.equal(windows[0].tabs.length, 4);
}

async function testRefusedAddressKeepsItsPlace() {
    reset();
    failUrl = 'https://example.test/two';
    await restore(savedWindow());
    assert.deepEqual(windows[0].tabs.slice(1).map(tab => tab.url),
        ['https://example.test/one', 'chrome://newtab/', 'https://example.test/three']);
}

async function testPopupTakesItsPageWhenFinished() {
    reset();
    const saved = savedWindow({type: 'popup', groups: [], tabs: [{url: 'https://example.test/app'}]});
    await restore(saved);
    assert.equal(createdWindows[0].type, 'popup');
    assert.deepEqual(windows[0].tabs.map(tab => tab.url), [MARKER]);
    await finish({active_index: 0, url: saved.tabs[0].url});
    assert.deepEqual(windows[0].tabs.map(tab => tab.url), [saved.tabs[0].url]);
}

async function testRestoreNeedsATokenAndTabs() {
    reset();
    await assert.rejects(restore(savedWindow(), 'short'), /token/);
    await assert.rejects(restore(savedWindow({tabs: []})), /token/);
    assert.equal(createdWindows.length, 0);
}

async function testParkingMarker() {
    reset();
    const target = chromeWindow(5, ['https://example.test/one', 'https://example.test/two']);
    windows = [target];
    const saved = await context.captureWindow(target, 0);
    const marker = 'b'.repeat(64);
    const prepare = {action: 'prepare_workspace_window', payload: {marker, window_id: 5, window: saved}};
    assert.equal((await context.dispatch(prepare)).prepared, true);
    assert.equal((await context.dispatch(prepare)).prepared, true);
    assert.equal(target.tabs.length, 3);
    assert.equal((await context.captureWindow(target, 0)).tabs.length, 2,
        'the parking marker is no part of the window');
    const cancel = {action: 'cancel_workspace_window', payload: {marker, window_id: 5}};
    assert.equal((await context.dispatch(cancel)).cancelled, true);
    assert.equal(target.tabs.length, 2);
}

async function testIdentificationLeases() {
    const identify = payload => context.dispatch({action: 'identify_window', payload});
    const release = payload => context.dispatch({action: 'release_window_identification', payload});
    const expire = () => context.dispatch({action: 'release_expired_identifications'});
    const ping = () => context.dispatch({action: 'ping'});
    const setup = () => {
        reset();
        windows = [chromeWindow(71, ['https://example.com/original', 'https://example.com/other'])];
        return windows[0].tabs.map(tab => tab.id);
    };
    for (const failure of ['title', 'create-reply']) {
        const ids = setup();
        if (failure === 'title') onGetTab = id => {
            if (!ids.includes(id)) { onGetTab = null; throw new Error('Title read failed'); }
        };
        if (failure === 'create-reply') onCreate = () => { throw new Error('Create reply failed'); };
        await assert.rejects(identify({window_id: 71, token: 'failed-identify'}), /failed/);
        assert.deepEqual(windows[0].tabs.map(tab => tab.id), ids,
            `${failure} failure must not orphan the created marker`);
        assert.equal(windows[0].tabs[0].active, true);
    }

    let ids = setup();
    let marker = await identify({window_id: 71, token: 'lost-caller'});
    assert.ok(Number.isFinite(marker.expires_at));
    await assert.rejects(identify({window_id: 71, token: 'competing-caller'}), /identification/);
    assert.equal((await ping()).active_identifications, 1, 'a second caller cannot discard a live lease');
    let cleanup = await expire();
    assert.equal(cleanup.released, 0);
    assert.equal(cleanup.live_identifications, 1, 'shutdown cleanup defers a live lease');
    leaseClock = marker.expires_at;
    cleanup = await expire();
    assert.equal(cleanup.released, 1, 'a cancelled caller cannot hold an expired lease forever');
    assert.equal(cleanup.active_identifications, 0);
    assert.deepEqual(windows[0].tabs.map(tab => tab.id), ids);
    assert.equal(windows[0].tabs[0].active, true);

    ids = setup();
    marker = await identify({window_id: 71, token: 'failed-release'});
    onRemoveTabs = () => { throw new Error('Removal rejected'); };
    assert.equal((await release(marker)).released, false, 'removal failure cannot report successful release');
    assert.equal((await ping()).active_identifications, 1);
    onRemoveTabs = null;
    assert.equal((await release(marker)).released, true);
    assert.equal((await release(marker)).released, true, 'a lost release reply is safely retryable');
    assert.deepEqual(windows[0].tabs.map(tab => tab.id), ids);

    setup();
    marker = await identify({window_id: 71, token: 'renewed'});
    const originalExpiry = marker.expires_at;
    leaseClock += 30000;
    const renewed = await context.dispatch({action: 'renew_window_identification', payload: marker});
    assert.ok(renewed.expires_at > originalExpiry);
    leaseClock = originalExpiry;
    assert.equal((await expire()).released, 0, 'renewed live identification cannot expire at its old deadline');
    leaseClock = renewed.expires_at;
    await assert.rejects(context.dispatch({action: 'renew_window_identification', payload: marker}), /Live matching/);
    const timers = [...leaseTimers.values()];
    assert.equal(timers.length, 1, 'renewal replaces the original cleanup timer');
    await timers[0]();
    assert.equal((await ping()).active_identifications, 0, 'timer cleans an orphan without a shutdown request');

    for (const failure of ['removal', 'sole-tab']) {
        setup();
        marker = await identify({window_id: 71, token: 'bounded-cleanup'});
        let removalAttempts = 0;
        if (failure === 'removal') onRemoveTabs = () => { removalAttempts += 1; throw new Error('Removal rejected'); };
        else windows[0].tabs = [findTab(marker.marker_tab_id)];
        leaseClock = marker.expires_at;
        await [...leaseTimers.values()][0]();
        assert.equal(leaseTimers.size, 0, `${failure} cannot schedule an endless expiry retry`);
        await context.dispatch({action: 'release_expired_identifications', payload: {automatic: true}});
        assert.equal(removalAttempts, failure === 'removal' ? 1 : 0);
        assert.equal((await ping()).expired_identifications, 1);
        if (failure === 'removal') {
            onRemoveTabs = null;
            assert.equal((await expire()).released, 1, 'explicit cleanup can retry after automatic failure');
        }
    }

    for (const change of ['active', 'url', 'pending', 'sole-tab']) {
        ids = setup();
        marker = await identify({window_id: 71, token: 'user-edit'});
        const tab = findTab(marker.marker_tab_id);
        if (change === 'active') windows[0].tabs.forEach(item => { item.active = item.id === ids[1]; });
        if (change === 'url') tab.url = 'https://example.com/user-page';
        if (change === 'pending') tab.pendingUrl = 'https://example.com/user-page';
        if (change === 'sole-tab') windows[0].tabs = [tab];
        leaseClock = marker.expires_at;
        cleanup = await expire();
        if (change === 'active') {
            assert.deepEqual(windows[0].tabs.map(item => item.id), ids);
            assert.equal(findTab(ids[1]).active, true, 'expiry must preserve the user-selected tab');
        } else {
            assert.ok(windows[0].tabs.some(item => item.id === marker.marker_tab_id),
                `${change}: cleanup must not close real content or the last tab`);
        }
        if (change === 'sole-tab') {
            assert.equal(cleanup.active_identifications, 1);
            assert.equal(cleanup.released, 0);
        }
    }

    ids = setup();
    marker = await identify({window_id: 71, token: 'wrong-token'});
    assert.equal((await release({...marker, token: 'other-token'})).released, false);
    assert.equal((await ping()).active_identifications, 1);
    assert.equal((await release({window_id: 71, token: marker.token})).released, true,
        'cancellation can release its known token even when the create reply was lost');

    for (const browserRestart of [false, true]) {
        setup();
        marker = await identify({window_id: 71, token: 'restart'});
        if (browserRestart) {
            for (const key of Object.keys(session)) delete session[key];
            windows[0].id = 72;
            windows[0].tabs.forEach(tab => { tab.windowId = 72; tab.id = nextTabId++; });
        }
        leaseTimers.clear(); // The old service worker no longer owns a timer.
        const restarted = vm.createContext({chrome, console, URL, Date: {now: () => leaseClock},
            setTimeout: callback => { const id = ++nextTimerId; leaseTimers.set(id, callback); return id; },
            clearTimeout: id => leaseTimers.delete(id)});
        vm.runInContext(definitions, restarted);
        leaseClock = marker.expires_at;
        cleanup = await restarted.dispatch({action: 'release_expired_identifications'});
        assert.equal(cleanup.released, 1, 'owned orphan remains recoverable after worker/browser restart');
        assert.equal(cleanup.active_identifications, 0);
        assert.equal(windows[0].tabs.length, 2);
        if (!browserRestart)
            assert.equal(windows[0].tabs[0].active, true, 'same-session cleanup restores the original active tab');
    }

    setup();
    marker = await identify({window_id: 71, token: 'duplicate-after-crash'});
    for (const key of Object.keys(session)) delete session[key];
    windows.push(chromeWindow(72, ['https://example.com/real', findTab(marker.marker_tab_id).url]));
    leaseClock = marker.expires_at;
    cleanup = await expire();
    assert.equal(cleanup.released, 0, 'durable journal cannot choose between duplicated restored markers');
    assert.equal(cleanup.active_identifications, 2);
    assert.equal(windows[0].tabs.length, 3);
    assert.equal(windows[1].tabs.length, 2);

    setup();
    marker = await identify({window_id: 71, token: 'lost-session-write'});
    // Model termination after durable commit but before the corresponding
    // session write: the old session map exists, but lacks the new lease.
    session.__wsctl_identification_leases = {};
    leaseClock = marker.expires_at;
    assert.equal((await expire()).released, 1, 'an older session map cannot hide durable ownership');
    assert.equal(windows[0].tabs.length, 2);

    setup();
    marker = await identify({window_id: 71, token: 'invalid-journal'});
    localStorage.__wsctl_identification_leases[marker.token].marker_url = 'https://example.com/original';
    localStorage.__wsctl_identification_leases[marker.token].marker_tab_id = windows[0].tabs[0].id;
    leaseClock = marker.expires_at;
    cleanup = await expire();
    assert.equal(cleanup.released, 0, 'journal entries cannot authorize closure of non-marker URLs');
    assert.equal(windows[0].tabs.length, 3);

    setup();
    windows[0].tabs.push({...chromeWindow(71, ['chrome-extension://test/identify.html?token=legacy']).tabs[0], index: 2});
    cleanup = await expire();
    assert.equal(cleanup.released, 0, 'unknown legacy marker has no proven expiry');
    assert.equal(cleanup.unowned_identifications, 1);
}

async function testNativeReconnect() {
    const ports = [];
    const timers = new Map();
    const config = {};
    let timerId = 0;
    let worker;
    let writes = 0;
    const mockChrome = {
        runtime: {
            getURL: name => `chrome-extension://test/${name}`,
            connectNative: () => {
                const port = {messages: [], disconnects: 0,
                    onMessage: {addListener: callback => { port.receive = callback; }},
                    onDisconnect: {addListener: callback => { port.disconnected = callback; }},
                    postMessage: message => port.messages.push(message),
                    // Chrome does not promise an initiator-side event here.
                    disconnect: () => { port.disconnects += 1; },
                };
                ports.push(port);
                return port;
            },
        },
        storage: {session: {get: async () => ({})}, local: {
            get: async () => ({...config}),
            set: async values => {
                writes += 1;
                const changes = Object.fromEntries(Object.entries(values).map(([key, value]) => [key, {oldValue: config[key], newValue: value}]));
                Object.assign(config, values);
                worker.onStorageChanged(changes, 'local');
            },
        }},
    };
    worker = vm.createContext({chrome: mockChrome, URL, console,
        setTimeout: callback => { const id = ++timerId; timers.set(id, callback); return id; },
        clearTimeout: id => timers.delete(id),
    });
    vm.runInContext(definitions, worker);
    await worker.connectNativeHost();
    assert.equal(ports.length, 1);
    await ports[0].receive({type: 'hello', ok: true, profile: 'Default', profileDirectory: 'Default'});
    assert.equal(writes, 0, 'unchanged hello defaults must not disconnect the first connection');
    await ports[0].receive({type: 'hello', ok: true, profile: 'Profile 1', profileDirectory: 'Profile 1'});
    assert.equal(ports[0].disconnects, 1);
    assert.equal(timers.size, 1, 'explicit local disconnect must schedule its own reconnect');
    const [id, reconnect] = [...timers][0];
    timers.delete(id);
    await reconnect();
    assert.equal(ports.length, 2);
    assert.equal(ports[1].messages[0].profileDirectory, 'Profile 1');
    ports[0].disconnected();
    assert.equal(timers.size, 0, 'late old-port disconnect must not clear the replacement');
    await worker.connectNativeHost();
    assert.equal(ports.length, 2, 'replacement port remains owned');
    await ports[1].receive({type: 'hello', ok: true, profile: 'Profile 1', profileDirectory: 'Profile 1'});
    assert.equal(ports[1].disconnects, 0, 'unchanged hello must not create a reconnect loop');
    worker.onStorageChanged({unrelated: {newValue: true}}, 'local');
    assert.equal(ports[1].disconnects, 0);
    ports[1].disconnected();
    assert.equal(timers.size, 1, 'remote disconnect retains bounded automatic retry');
}

async function testInstalledBuildActivation() {
    const oldRevision = 'r-' + '1'.repeat(24);
    const newRevision = 'r-' + '2'.repeat(24);
    const local = {};
    let open = [];
    let reloads = 0;
    function worker() {
        const mockChrome = {
            runtime: {getURL: name => `chrome-extension://test/${name}`, reload: () => {
                reloads += 1;
            }},
            storage: {
                local: {get: async () => ({...local}), set: async value => Object.assign(local, value)},
                session: {get: async () => ({})},
            },
            windows: {getAll: async () => open},
        };
        const result = vm.createContext({chrome: mockChrome, URL, console,
            WSCTL_BUILD_REVISION: oldRevision, setTimeout, clearTimeout});
        vm.runInContext(definitions, result);
        return result;
    }
    let current = worker();
    await current.activateInstalledBuild({revision: oldRevision}, null);
    await current.activateInstalledBuild({revision: 'development'}, null);
    assert.equal(reloads, 0, 'same or unknown installed build never reloads');
    open = [chromeWindow(7, ['chrome-extension://test/identify.html?token=held'])];
    await current.activateInstalledBuild({revision: newRevision}, null);
    assert.equal(reloads, 0, 'identification lease must survive mismatch');
    await assert.rejects(current.dispatch({action: 'restore_window'}), /activation is pending/);
    await current.activateInstalledBuild({revision: oldRevision}, null);
    assert.equal(vm.runInContext('activationPending', current), false,
        'rollback to the loaded build clears pending activation');
    open = [];
    vm.runInContext('activeNativeMutations = 1', current);
    await current.activateInstalledBuild({revision: newRevision}, null);
    assert.equal(reloads, 0, 'in-flight work must survive mismatch');
    vm.runInContext('activeNativeMutations = 0', current);
    await current.activateInstalledBuild({revision: newRevision}, null);
    assert.equal(reloads, 1);
    assert.equal(local.activationAttempt, newRevision);
    current = worker(); // Even a failed reload with the old worker cannot loop.
    await current.activateInstalledBuild({revision: newRevision}, null);
    assert.equal(reloads, 1, 'local guard survives extension reload and worker replacement');
}

async function main() {
    await testRestoreAnswersBeforePagesLoad();
    await testRestoreAdoptsTheStartWindow();
    await testRefusedAddressKeepsItsPlace();
    await testPopupTakesItsPageWhenFinished();
    await testRestoreNeedsATokenAndTabs();
    await testParkingMarker();
    await testIdentificationLeases();
    await testNativeReconnect();
    await testInstalledBuildActivation();
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
