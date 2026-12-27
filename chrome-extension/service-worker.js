// Capture build identity once when this worker loads; never read the install pointer.
if (globalThis.WSCTL_BUILD_REVISION === undefined && typeof importScripts === 'function') {
    try { importScripts('buildInfo.js'); } catch (_) { /* explicit development checkout */ }
}
const BUILD_REVISION = globalThis.WSCTL_BUILD_REVISION ?? 'development';
const NATIVE_HOST = 'org.sagecat.workspace_state';
const PROTOCOL_VERSION = 3;
// A restored window starts as this page, so its title names it at once. wsctl
// also starts a closed Chrome with it (bootstrap_url in browser.py).
const RESTORE_MARKER = 'data:text/html,<title>wsctl-bootstrap-';

const DEFAULT_CONFIG = {
    profile: 'Default',
    profileDirectory: 'Default',
    appId: 'google-chrome',
};

let nativePort = null;
let nativeConnectionPending = false;
let nativeConnectionGeneration = 0;
let reconnectTimer = null;
let activeNativeMutations = 0;
let activationPending = false;
const MUTATING_ACTIONS = new Set(['restore_window', 'finish_window']);

async function configuration() {
    const stored = await chrome.storage.local.get(null);
    return {
        ...DEFAULT_CONFIG,
        ...stored,
        profileConfigured: Boolean(stored.profileConfigured),
    };
}

async function profileEmail() {
    try {
        const identity = await chrome.identity.getProfileUserInfo({accountStatus: 'ANY'});
        return identity.email ?? '';
    } catch (_error) {
        return '';
    }
}

function normalizeWindowState(state) {
    return state === 'locked-fullscreen' ? 'fullscreen' : state;
}

function restoreMarker(tab) {
    const url = tab.pendingUrl || tab.url || '';
    return url.startsWith('data:text/html,') ? /wsctl-bootstrap-([0-9a-f]{32})/.exec(url)?.[1] ?? null : null;
}

// Tabs that are not wsctl's own. A window of nothing else is shown as it is.
function ownContent(window) {
    const tabs = (window.tabs ?? []).filter(tab => !restoreMarker(tab));
    return tabs.length ? {...window, tabs} : window;
}

function browserWindowSummary(window) {
    window = ownContent(window);
    const activeTab = (window.tabs ?? []).find(tab => tab.active);
    return {
        id: window.id,
        type: window.type,
        incognito: Boolean(window.incognito),
        tabs: (window.tabs ?? []).map(tab => tab.pendingUrl ?? tab.url ?? 'chrome://newtab/'),
        active_title: activeTab?.title ?? '',
    };
}

async function listBrowserWindows() {
    const windows = await chrome.windows.getAll({
        populate: true,
        windowTypes: ['normal', 'popup'],
    });
    return windows.map(browserWindowSummary);
}

// wsctl leaves out a window that still has its marker, because it is not finished.
async function captureWindow(window, ordinal) {
    const groups = await chrome.tabGroups.query({windowId: window.id});
    groups.sort((left, right) => left.id - right.id);
    const groupIds = new Map(groups.map((group, index) => [group.id, `group-${index + 1}`]));
    const tabs = [...(window.tabs ?? [])].sort((left, right) => left.index - right.index);
    return {
        id: `window-${ordinal + 1}`,
        runtime_window_id: window.id,
        type: window.type,
        state: normalizeWindowState(window.state),
        focused: window.focused,
        incognito: window.incognito,
        always_on_top: window.alwaysOnTop,
        bounds: {
            left: window.left ?? 0,
            top: window.top ?? 0,
            width: window.width ?? 1000,
            height: window.height ?? 700,
        },
        groups: groups.map((group, index) => ({
            id: `group-${index + 1}`,
            title: group.title ?? '',
            color: group.color,
            collapsed: group.collapsed,
        })),
        tabs: tabs.map(tab => ({
            url: tab.pendingUrl ?? tab.url ?? 'chrome://newtab/',
            title: tab.title ?? '',
            pinned: Boolean(tab.pinned),
            active: Boolean(tab.active),
            group: groupIds.get(tab.groupId) ?? null,
        })),
    };
}

async function captureBrowser() {
    const config = await configuration();
    const windows = await chrome.windows.getAll({
        populate: true,
        windowTypes: ['normal', 'popup'],
    });
    windows.sort((left, right) => left.id - right.id);
    return {
        profile: config.profile,
        profile_directory: config.profileDirectory,
        app_id: config.appId,
        windows: await Promise.all(windows.map(captureWindow)),
    };
}

async function findMarkerTab(token) {
    const windows = await chrome.windows.getAll({populate: true, windowTypes: ['normal', 'popup']});
    return windows.flatMap(window => window.tabs ?? []).find(tab => restoreMarker(tab) === token) ?? null;
}

async function openTab(windowId, saved) {
    const properties = {windowId, active: false, pinned: Boolean(saved.pinned)};
    try {
        return await chrome.tabs.create({...properties, url: saved.url});
    } catch (_error) {
        // Chrome refuses some addresses; the other tabs keep their places.
        return chrome.tabs.create({...properties, url: 'chrome://newtab/'});
    }
}

async function groupTabs(windowId, saved, tabs) {
    for (const group of saved.groups ?? []) {
        const tabIds = saved.tabs.flatMap((tab, index) =>
            tab.group === group.id && !tab.pinned ? [tabs[index].id] : []);
        if (!tabIds.length)
            continue;
        try {
            const groupId = await chrome.tabs.group({createProperties: {windowId}, tabIds});
            await chrome.tabGroups.update(groupId,
                {title: group.title ?? '', color: group.color, collapsed: Boolean(group.collapsed)});
        } catch (_error) {
            // The tabs are there; a group Chrome refuses does not undo them.
        }
    }
}

// Answers without waiting for any page. The window is the one Chrome was
// started with, if wsctl started it, else a new unfocused one.
async function restoreWindow({window: saved, token}) {
    if (!/^[0-9a-f]{32}$/.test(token ?? '') || !saved?.tabs?.length)
        throw new Error('A saved window and its token are required');
    const type = saved.type === 'popup' ? 'popup' : 'normal';
    let marker = await findMarkerTab(token);
    if (!marker) {
        // While Chrome builds a popup, it may put its own size over one that GNOME gives it.
        const {width, height} = type === 'popup' && saved.bounds || {};
        const created = await chrome.windows.create(
            {url: `${RESTORE_MARKER}${token}</title>`, focused: false, type, ...width && height && {width, height}});
        marker = created.tabs[0];
    }
    // A popup holds one tab, which takes its address when it is finished.
    if (type === 'normal') {
        const tabs = [];
        for (const tab of saved.tabs)
            tabs.push(await openTab(marker.windowId, tab));
        await groupTabs(marker.windowId, saved, tabs);
    }
    return {window_id: marker.windowId};
}

// Select the saved tab and remove the marker. A window that got no other tab
// closes with it.
async function finishWindow({token, active_index: active = 0, url}) {
    const marker = await findMarkerTab(token);
    if (!marker)
        return {finished: false};
    if (url) {
        await chrome.tabs.update(marker.id, {url});
        return {finished: true};
    }
    const tabs = (await chrome.tabs.query({windowId: marker.windowId}))
        .filter(tab => tab.id !== marker.id).sort((left, right) => left.index - right.index);
    if (tabs.length)
        await chrome.tabs.update((tabs[active] ?? tabs[0]).id, {active: true});
    await chrome.tabs.remove(marker.id);
    return {finished: true};
}

async function dispatchAction(message) {
    switch (message.action) {
    case 'ping': {
        const config = await configuration();
        return {
            profile: config.profile,
            protocol_version: PROTOCOL_VERSION,
            build: {revision: BUILD_REVISION},
            activation_pending: activationPending,
            capabilities: [
                'capture',
                'list_windows',
                'restore_window',
                'finish_window',
                'installed_build_activation',
                'exact_capture_identity',
                'runtime_build',
            ],
        };
    }
    case 'capture':
        return captureBrowser();
    case 'list_windows':
        return listBrowserWindows();
    case 'restore_window':
        return restoreWindow(message.payload ?? {});
    case 'finish_window':
        return finishWindow(message.payload ?? {});
    default:
        throw new Error(`Unknown wsctl action: ${message.action}`);
    }
}

async function dispatch(message) {
    const mutating = MUTATING_ACTIONS.has(message.action);
    if (mutating && activationPending)
        throw new Error('Chrome companion activation is pending; reload the companion when restoration is idle');
    if (mutating)
        activeNativeMutations += 1;
    try {
        return await dispatchAction(message);
    } finally {
        if (mutating)
            activeNativeMutations -= 1;
    }
}

function scheduleNativeReconnect() {
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        return connectNativeHost();
    }, 5000);
}

function resetNativeConnection() {
    nativeConnectionGeneration += 1;
    const port = nativePort;
    // Explicit disconnect need not emit onDisconnect on the initiating side.
    // Release our ownership first so a late event cannot clear a newer port.
    nativePort = null;
    try { port?.disconnect(); } catch (_) { /* already disconnected */ }
    scheduleNativeReconnect();
}

async function activateInstalledBuild(build, port) {
    const revision = build?.revision;
    if (revision === BUILD_REVISION) {
        activationPending = false;
        return;
    }
    if (!/^r-[a-f0-9]{24}$/.test(revision ?? '') || BUILD_REVISION === 'development')
        return;
    activationPending = true;
    const stored = await chrome.storage.local.get('activationAttempt');
    if (port !== nativePort || activeNativeMutations)
        return;
    // Local storage survives runtime.reload(), so a failed reload is not repeated.
    if (stored.activationAttempt === revision)
        return;
    await chrome.storage.local.set({activationAttempt: revision});
    if (port === nativePort && !activeNativeMutations)
        chrome.runtime.reload();
}

async function onNativeMessage(message, port = nativePort) {
    if (port !== nativePort)
        return;
    if (message.type === 'hello') {
        if (message.ok)
            await activateInstalledBuild(message.installed_companion_build, port);
        const config = await configuration();
        if (port !== nativePort)
            return;
        const profile = message.profile ?? message.profileDirectory;
        if (message.ok && !config.profileConfigured && message.profileDirectory &&
            (config.profile !== profile || config.profileDirectory !== message.profileDirectory)) {
            await chrome.storage.local.set({profile, profileDirectory: message.profileDirectory});
        }
        return;
    }
    try {
        const result = await dispatch(message);
        if (nativePort === port)
            port?.postMessage({id: message.id, ok: true, result});
    } catch (error) {
        if (nativePort === port)
            port?.postMessage({id: message.id, ok: false, error: error.message});
    }
}

async function connectNativeHost() {
    if (nativePort || nativeConnectionPending)
        return;
    nativeConnectionPending = true;
    const generation = nativeConnectionGeneration;
    let port = null;
    try {
        const config = await configuration();
        if (generation !== nativeConnectionGeneration)
            return;
        port = chrome.runtime.connectNative(NATIVE_HOST);
        nativePort = port;
        port.onMessage.addListener(message => onNativeMessage(message, port));
        port.onDisconnect.addListener(() => {
            void chrome.runtime.lastError;
            if (nativePort !== port)
                return;
            nativePort = null;
            scheduleNativeReconnect();
        });
        const email = await profileEmail();
        if (nativePort !== port)
            return;
        port.postMessage({
            type: 'hello',
            profile: config.profile,
            profileDirectory: config.profileDirectory,
            profileConfigured: config.profileConfigured,
            profileEmail: email,
        });
    } catch (_error) {
        if (nativePort === port)
            nativePort = null;
        try { port?.disconnect(); } catch (_) { /* already disconnected */ }
    } finally {
        nativeConnectionPending = false;
        if (!nativePort)
            scheduleNativeReconnect();
    }
}

function onStorageChanged(changes, areaName) {
    if (areaName !== 'local')
        return;
    const connectionKeys = ['profile', 'profileDirectory', 'profileConfigured'];
    if (connectionKeys.some(key => Object.hasOwn(changes, key)))
        resetNativeConnection();
}

chrome.runtime.onInstalled.addListener(connectNativeHost);
chrome.runtime.onStartup.addListener(connectNativeHost);
chrome.storage.onChanged.addListener(onStorageChanged);
connectNativeHost();
