'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const localStorage = {};
let windows = [];
let nativeGroups = [];
let closedWindows = [];
let nextWindowId = 100;
let nextTabId = 1000;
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
            return Object.assign(findWindow(id), changes);
        },
        remove: async id => {
            windows = windows.filter(window => window.id !== id);
        },
    },
    sessions: {
        getRecentlyClosed: async () => [{tab: {url: 'https://example.test/closed'}},
            ...closedWindows.map(window => ({window: structuredClone(window)}))],
        // A tab in a group opens at the address that the group kept.
        restore: async sessionId => {
            const closed = closedWindows.find(window => window.sessionId === sessionId);
            if (!closed)
                throw new Error('No such closed window');
            closedWindows = closedWindows.filter(window => window !== closed);
            const window = chromeWindow(nextWindowId++, []);
            window.tabs = closed.tabs.map((tab, index) => ({...chromeWindow(window.id, [tab.url]).tabs[0],
                index, active: index === 0, pinned: tab.pinned, groupId: tab.kept ? 7 : -1,
                ...tab.kept && {url: '', pendingUrl: tab.kept}}));
            windows.push(window);
            return {window: structuredClone(window)};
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
            const removed = new Set(Array.isArray(ids) ? ids : [ids]);
            windows.forEach(window => { window.tabs = window.tabs.filter(tab => !removed.has(tab.id)); });
        },
        get: async id => structuredClone(findTab(id)),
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
            if (data.active ?? true) {
                window.tabs.forEach(item => { item.active = false; });
                tab.active = true;
            }
            window.tabs.push(tab);
            return tab;
        },
    },
};

const workerPath = path.join(__dirname, '..', 'chrome-extension', 'service-worker.js');
const definitions = fs.readFileSync(workerPath, 'utf8').split('\nchrome.runtime.onInstalled.addListener')[0];
const context = vm.createContext({chrome, console, URL, WSCTL_BUILD_REVISION: 'test-release', setTimeout, clearTimeout});
vm.runInContext(definitions, context, {filename: workerPath});

function reset() {
    for (const key of Object.keys(localStorage))
        delete localStorage[key];
    windows = [];
    nativeGroups = [];
    closedWindows = [];
    createdWindows.length = 0;
    failUrl = null;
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

async function testCaptureShowsWhichWindowIsNotFinished() {
    reset();
    windows = [chromeWindow(5, ['https://example.test/open'])];
    const running = restore(savedWindow());
    const urls = async () => [...(await context.dispatch({action: 'capture'})).windows]
        .map(window => [...window.tabs].map(tab => tab.url));
    assert.deepEqual((await urls())[0], ['https://example.test/open'], 'a running restore holds up no save');
    await running;
    assert.equal((await urls())[1][0], MARKER);
    await finish();
    assert.deepEqual((await urls())[1], savedWindow().tabs.map(tab => tab.url));
}

function closedWindow(sessionId, changes = {}) {
    return {sessionId, tabs: savedWindow().tabs.map(({url, pinned = false}) => ({url, pinned})), ...changes};
}

async function testTheWindowThatChromeClosedComesBack() {
    reset();
    const [one, two, three] = closedWindow('x').tabs;
    closedWindows = [closedWindow('shorter', {tabs: [one, two]}),
        closedWindow('unpinned', {tabs: [{...one, pinned: false}, two, three]}),
        closedWindow('elsewhere', {tabs: [one, two, {...three, url: 'https://example.test/other'}]}),
        closedWindow('last', {tabs: [one, {...two, kept: 'https://example.test/older'}, {...three, kept: three.url}]}),
        closedWindow('before')];
    const {window_id: id} = await restore(savedWindow());
    assert.deepEqual(closedWindows.map(window => window.sessionId), ['shorter', 'unpinned', 'elsewhere', 'before']);
    const [window] = windows;
    assert.equal(window.id, id);
    assert.equal(createdWindows.length, 0);
    assert.equal(nativeGroups.length, 0, 'no group is made anew');
    assert.deepEqual(window.tabs.map(tab => [tab.url || tab.pendingUrl, tab.active]),
        [...savedWindow().tabs.map(tab => [tab.url, false]), [MARKER, true]], 'the saved addresses, and the marker shown');
    await finish();
    assert.deepEqual(window.tabs.map(tab => [tab.url || tab.pendingUrl, tab.active]),
        savedWindow().tabs.map(tab => [tab.url, Boolean(tab.active)]));
}

async function testTwoWindowsThatLookTheSameTakeOneClosedWindowEach() {
    reset();
    closedWindows = [closedWindow('first twin'), closedWindow('second twin')];
    const answers = await Promise.all([restore(savedWindow()), restore(savedWindow(), 'b'.repeat(32))]);
    assert.notEqual(answers[0].window_id, answers[1].window_id);
    assert.deepEqual([closedWindows.length, createdWindows.length], [0, 0]);
}

async function testTheStartWindowGoesWithThePinnedTabsThatChromeAdded() {
    reset();
    const start = chromeWindow(5, ['https://example.test/one', MARKER]);
    start.tabs[0].pinned = true;
    windows = [start, chromeWindow(6, ['https://example.test/open'])];
    assert.deepEqual([...await context.listBrowserWindows()].map(window => [...window.tabs]),
        [[MARKER], ['https://example.test/open']]);
    const {windows: captured} = await context.dispatch({action: 'capture'});
    assert.deepEqual([...captured[0].tabs].map(tab => tab.url), [MARKER], 'a save leaves it out');
    await finish({start: true});
    assert.deepEqual(windows.map(window => window.id), [6]);
    // A Chrome that brings its own windows back may show the marker in one of them.
    windows = [chromeWindow(5, ['https://example.test/one', 'https://example.test/two', MARKER])];
    await finish({start: true});
    assert.deepEqual(windows[0].tabs.map(tab => tab.url), ['https://example.test/one', 'https://example.test/two']);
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
    const saved = savedWindow({type: 'popup', groups: [], tabs: [{url: 'https://example.test/app'}],
        bounds: {left: 5, top: 5, width: 500, height: 400}});
    await restore(saved);
    assert.equal(createdWindows[0].type, 'popup');
    assert.deepEqual([createdWindows[0].width, createdWindows[0].height], [500, 400]);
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
        storage: {local: {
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
    let reloads = 0;
    function worker() {
        const mockChrome = {
            runtime: {getURL: name => `chrome-extension://test/${name}`, reload: () => {
                reloads += 1;
            }},
            storage: {
                local: {get: async () => ({...local}), set: async value => Object.assign(local, value)},
            },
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
    vm.runInContext('activeNativeMutations = 1', current);
    await current.activateInstalledBuild({revision: newRevision}, null);
    assert.equal(reloads, 0, 'in-flight work must survive mismatch');
    await assert.rejects(current.dispatch({action: 'restore_window'}), /activation is pending/);
    await current.activateInstalledBuild({revision: oldRevision}, null);
    assert.equal(vm.runInContext('activationPending', current), false,
        'rollback to the loaded build clears pending activation');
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
    await testCaptureShowsWhichWindowIsNotFinished();
    await testTheWindowThatChromeClosedComesBack();
    await testTwoWindowsThatLookTheSameTakeOneClosedWindowEach();
    await testTheStartWindowGoesWithThePinnedTabsThatChromeAdded();
    await testRefusedAddressKeepsItsPlace();
    await testPopupTakesItsPageWhenFinished();
    await testRestoreNeedsATokenAndTabs();
    await testNativeReconnect();
    await testInstalledBuildActivation();
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
