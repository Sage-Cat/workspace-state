// Capture build identity once when this worker loads; never read the install pointer.
if (globalThis.WSCTL_BUILD_REVISION === undefined && typeof importScripts === 'function') {
    try { importScripts('buildInfo.js'); } catch (_) { /* explicit development checkout */ }
}
const BUILD_REVISION = globalThis.WSCTL_BUILD_REVISION ?? 'development';
const NATIVE_HOST = 'org.sagecat.workspace_state';
const PROTOCOL_VERSION = 3;
const IDENTIFY_PAGE = chrome.runtime.getURL('identify.html');
// A native browser page keeps its origin after session restore, so extension
// reload cannot close it as an extension-owned tab.
const WORKSPACE_MARKER_PREFIX = 'chrome://version/#wsctl-workspace-';
const IDENTIFICATION_LEASE_KEY = '__wsctl_identification_leases';
const IDENTIFICATION_LEASE_MS = 60000;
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
let identificationQueue = Promise.resolve();
let identificationTimer = null;
const MUTATING_ACTIONS = new Set([
    'restore_window', 'finish_window', 'identify_window',
    'release_window_identification', 'release_expired_identifications',
    'renew_window_identification',
    'prepare_workspace_window', 'cancel_workspace_window',
]);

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
    const content = workspaceContent(window);
    const tabs = (content.tabs ?? []).filter(tab => !restoreMarker(tab));
    return tabs.length ? {...content, tabs} : content;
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
        focused: Boolean(window.focused),
        state: normalizeWindowState(window.state),
        bounds: {
            left: window.left ?? 0,
            top: window.top ?? 0,
            width: window.width ?? 0,
            height: window.height ?? 0,
        },
    };
}

async function listBrowserWindows() {
    const windows = await chrome.windows.getAll({
        populate: true,
        windowTypes: ['normal', 'popup'],
    });
    return windows.map(browserWindowSummary);
}

async function captureWindow(window, ordinal, runtimeIdentity = false) {
    window = ownContent(window);
    const groups = await chrome.tabGroups.query({windowId: window.id});
    groups.sort((left, right) => left.id - right.id);
    const groupIds = new Map(groups.map((group, index) => [group.id, `group-${index + 1}`]));
    const tabs = [...(window.tabs ?? [])].sort((left, right) => left.index - right.index);
    return {
        id: `window-${ordinal + 1}`,
        runtime_window_id: window.id,
        ...(runtimeIdentity ? {runtime_identity: {
            tabs: tabs.map(tab => [tab.id, tab.groupId ?? -1]),
            groups: groups.map(group => group.id),
        }} : {}),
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

async function captureBrowser(payload = {}) {
    if (activeNativeMutations)
        throw new Error('Chrome native mutations are still active; checkpoint preserved');
    const config = await configuration();
    const windows = await chrome.windows.getAll({
        populate: true,
        windowTypes: ['normal', 'popup'],
    });
    if (activeNativeMutations || windows.some(window => (window.tabs ?? []).some(tab =>
        (tab.pendingUrl ?? tab.url ?? '').startsWith(IDENTIFY_PAGE))))
        throw new Error('Chrome identification or native mutations are still active; checkpoint preserved');
    windows.sort((left, right) => left.id - right.id);
    return {
        profile: config.profile,
        profile_directory: config.profileDirectory,
        app_id: config.appId,
        windows: await Promise.all(windows.map((window, index) =>
            captureWindow(window, index, payload.runtime_identity === true))),
    };
}

function reconciliationSignature(window) {
    const tabs = window.tabs ?? [];
    const groups = new Map((window.groups ?? []).map(group => [group.id, [
        tabs.flatMap((tab, index) => tab.group === group.id ? [index] : []),
        group.title ?? '', group.color, Boolean(group.collapsed),
    ]]));
    return JSON.stringify([window.type, Boolean(window.incognito), tabs.map(tab => [
        tab.url, Boolean(tab.pinned), groups.get(tab.group) ?? null,
    ])]);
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
        const created = await chrome.windows.create(
            {url: `${RESTORE_MARKER}${token}</title>`, focused: false, type});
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

function workspaceMarkerUrl(marker) {
    if (typeof marker !== 'string' || !/^[a-f0-9]{64}$/.test(marker))
        throw new Error('Invalid workspace marker');
    return WORKSPACE_MARKER_PREFIX + marker;
}

function workspaceMarkerAddress(address) {
    if (typeof address !== 'string' || !address.startsWith(WORKSPACE_MARKER_PREFIX))
        return null;
    const parsed = /^([a-f0-9]{64})(?:-(rebuild|ready|placed|(?:rebuild-)?group-(?:0|[1-9][0-9]*)))?$/
        .exec(address.slice(WORKSPACE_MARKER_PREFIX.length));
    return parsed ? {url: WORKSPACE_MARKER_PREFIX + parsed[1], phase: parsed[2] ?? 'parked'} : null;
}

function workspaceMarkers(window) {
    return (window.tabs ?? []).flatMap(tab => {
        const pending = workspaceMarkerAddress(tab.pendingUrl);
        const committed = workspaceMarkerAddress(tab.url);
        const marker = pending ?? committed;
        if (!marker)
            return [];
        return [{...marker, tab, committed, unsafeNavigation: Boolean(tab.pendingUrl &&
            (!pending || (committed && committed.url !== pending.url)))}];
    });
}

function disposableWorkspaceMarker(window, marker) {
    const {tab, committed, unsafeNavigation} = marker;
    return window.type === 'normal' && !window.incognito && !unsafeNavigation &&
        !tab.pinned && !(tab.groupId >= 0) && committed && !tab.active && window.tabs.length > 1;
}

function workspaceContent(window, url) {
    const markers = workspaceMarkers(window);
    if (markers.length === 1 && (!url || markers[0].url === url) && disposableWorkspaceMarker(window, markers[0]))
        return {...window, tabs: window.tabs.filter(tab => tab.id !== markers[0].tab.id)};
    return window;
}

function requireWorkspaceMarker(window, url) {
    const markers = workspaceMarkers(window);
    if (markers.length !== 1 || markers[0].url !== url ||
        !disposableWorkspaceMarker(window, markers[0]))
        throw new Error('Workspace marker is absent, ambiguous or no longer a disposable tab');
    return markers[0];
}

function markedWorkspaceWindows(windows, url) {
    return windows.filter(window => workspaceMarkers(window).some(marker =>
        marker.url === url || marker.committed?.url === url));
}

async function waitForWorkspaceMarker(tabId, windowId, address, previous = []) {
    // Chrome can expose the previous committed *or pending* fragment while
    // acknowledging a same-document navigation. Only the exact previously
    // observed addresses of this marker are valid; a foreign navigation,
    // altered tab or different workspace marker still fails closed.
    const prior = new Set(previous);
    const base = workspaceMarkerAddress(address)?.url;
    for (let attempt = 0; attempt < 50; attempt += 1) {
        const tab = await chrome.tabs.get(tabId);
        const knownCommitted = tab.url === address || prior.has(tab.url);
        const knownPending = !tab.pendingUrl || tab.pendingUrl === address ||
            (prior.has(tab.pendingUrl) && workspaceMarkerAddress(tab.pendingUrl)?.url === base);
        if (tab.windowId !== windowId || !knownCommitted || !knownPending || tab.pinned || tab.groupId >= 0)
            throw new Error('Chrome workspace marker changed before it could be saved');
        if (!tab.pendingUrl && tab.url === address)
            return;
        await new Promise(resolve => setTimeout(resolve, 20));
    }
    throw new Error('Chrome workspace marker navigation did not commit');
}

async function prepareWorkspaceWindow(payload) {
    const url = workspaceMarkerUrl(payload.marker);
    const window = await chrome.windows.get(payload.window_id, {populate: true});
    if (window.incognito || window.type !== 'normal')
        throw new Error('Only regular Chrome windows can be parked');
    const existing = workspaceMarkers(window);
    if (existing.length)
        requireWorkspaceMarker(window, url);
    const original = workspaceContent(window, url);
    if (reconciliationSignature(await captureWindow(original, 0)) !== reconciliationSignature(payload.window))
        throw new Error('Chrome tabs or groups changed after the workspace was saved');
    if (!existing.length) {
        const tab = await chrome.tabs.create({windowId: window.id, url, active: false});
        await waitForWorkspaceMarker(tab.id, window.id, url, [undefined, '', 'about:blank', 'chrome://newtab/']);
    }
    return {prepared: true};
}

async function cancelWorkspaceWindow(payload) {
    const url = workspaceMarkerUrl(payload.marker);
    const windows = markedWorkspaceWindows(await chrome.windows.getAll({populate: true}), url);
    if (windows.length > 1 || (windows.length && Number.isInteger(payload.window_id) &&
        windows[0].id !== payload.window_id))
        throw new Error('Workspace marker does not identify exactly the expected window');
    if (windows.length) {
        const window = await chrome.windows.get(windows[0].id, {populate: true});
        const marker = requireWorkspaceMarker(window, url);
        await chrome.tabs.remove(marker.tab.id);
    }
    return {cancelled: true};
}

function isIdentificationPage(value) {
    try {
        const url = new URL(value);
        return `${url.protocol}//${url.host}${url.pathname}` === IDENTIFY_PAGE;
    } catch (_) {
        return false;
    }
}

function hasIdentificationPage(tab) {
    return isIdentificationPage(tab.url) || isIdentificationPage(tab.pendingUrl);
}

function identificationTask(callback) {
    const task = identificationQueue.then(callback);
    identificationQueue = task.catch(() => {});
    return task;
}

async function identificationLeases() {
    const stored = await chrome.storage.session.get(IDENTIFICATION_LEASE_KEY);
    const current = stored[IDENTIFICATION_LEASE_KEY] ?? {};
    // Chrome can restore the marker after a browser crash while session
    // storage (and every numeric tab/window identity) has been replaced.
    // Only a unique exact URL from our durable ownership journal can be
    // adopted; never infer ownership from the identify.html path alone.
    const journal = await chrome.storage.local.get(IDENTIFICATION_LEASE_KEY);
    const leases = journal[IDENTIFICATION_LEASE_KEY] ?? {};
    if (!Object.values(leases).some(ownedIdentification))
        return leases;
    const windows = await chrome.windows.getAll({populate: true, windowTypes: ['normal', 'popup']});
    return Object.fromEntries(Object.entries(leases).map(([token, lease]) => {
        if (!ownedIdentification(lease))
            return [token, lease];
        // The durable journal is authoritative even if a session-storage write
        // was interrupted. Session data only corroborates this browser's IDs.
        const observed = current[token];
        if (ownedIdentification(observed) && observed.window_id === lease.window_id &&
            observed.marker_tab_id === lease.marker_tab_id &&
            observed.previous_active_tab_id === lease.previous_active_tab_id)
            return [token, lease];
        const matches = windows.flatMap(window => (window.tabs ?? [])
            .filter(tab => exactIdentificationTab(tab, lease)).map(tab => ({window, tab})));
        if (matches.length === 1) {
            const {window, tab} = matches[0];
            return [token, {...lease, window_id: window.id, marker_tab_id: tab.id,
                previous_active_tab_id: null}];
        }
        return [token, {...lease, previous_active_tab_id: null, ambiguous: matches.length > 1}];
    }));
}

function ownedIdentification(lease) {
    return lease?.kind === 'identification-lease-v1' && Number.isInteger(lease.window_id) &&
        typeof lease.token === 'string' && Boolean(lease.token) && Number.isFinite(lease.expires_at) &&
        lease.marker_url === `${IDENTIFY_PAGE}?token=${encodeURIComponent(lease.token)}` &&
        (lease.marker_tab_id === null || Number.isInteger(lease.marker_tab_id));
}

function exactIdentificationTab(tab, lease) {
    return tab && (tab.url === lease.marker_url || (!tab.url && tab.pendingUrl === lease.marker_url)) &&
        (!tab.pendingUrl || tab.pendingUrl === lease.marker_url);
}

function scheduleIdentificationCleanup(leases) {
    clearTimeout(identificationTimer);
    identificationTimer = null;
    const deadlines = Object.values(leases).filter(lease => ownedIdentification(lease) &&
        lease.automatic_cleanup_expiry !== lease.expires_at).map(lease => lease.expires_at);
    if (deadlines.length) {
        // The native connection normally keeps this worker alive. Session
        // storage and explicit expiry cleanup cover worker suspension/restart.
        identificationTimer = setTimeout(() => {
            identificationTimer = null;
            return dispatch({action: 'release_expired_identifications', payload: {automatic: true}}).catch(() => {});
        }, Math.max(5000, Math.min(...deadlines) - Date.now()));
    }
}

async function saveIdentificationLeases(leases) {
    await chrome.storage.local.set({[IDENTIFICATION_LEASE_KEY]: leases});
    await chrome.storage.session.set({[IDENTIFICATION_LEASE_KEY]: leases});
    scheduleIdentificationCleanup(leases);
}

async function identificationStatus(windows, leases = null) {
    leases ??= await identificationLeases();
    const result = {active_identifications: 0, live_identifications: 0,
        expired_identifications: 0, unowned_identifications: 0};
    for (const window of windows) {
        for (const tab of (window.tabs ?? []).filter(hasIdentificationPage)) {
            result.active_identifications += 1;
            const lease = Object.values(leases).find(item => ownedIdentification(item) &&
                item.window_id === window.id && item.marker_tab_id === tab.id && exactIdentificationTab(tab, item));
            if (!lease)
                result.unowned_identifications += 1;
            else if (lease.expires_at > Date.now())
                result.live_identifications += 1;
            else
                result.expired_identifications += 1;
        }
    }
    return result;
}

async function removeOwnedIdentification(lease) {
    // A missing reply is not proof that a tab closed. Query the window again,
    // retain failed cleanup for retry, and never remove navigated or sole tabs.
    if (lease.ambiguous)
        return {released: false, reason: 'Restored identification marker is ambiguous'};
    const windows = await chrome.windows.getAll({populate: true, windowTypes: ['normal', 'popup']});
    const window = windows.find(item => item.id === lease.window_id);
    if (!window)
        return {released: true};
    const candidates = (window.tabs ?? []).filter(tab => Number.isInteger(lease.marker_tab_id)
        ? tab.id === lease.marker_tab_id : exactIdentificationTab(tab, lease));
    if (candidates.length > 1)
        return {released: false, reason: 'Identification marker is ambiguous'};
    const marker = candidates[0];
    if (!exactIdentificationTab(marker, lease))
        return {released: true}; // The user navigated or closed it; preserve their page/selection.
    if (window.tabs.length <= 1 || marker.pinned || (marker.groupId ?? -1) >= 0)
        return {released: false, reason: 'Identification marker is the last tab, pinned or grouped'};
    if (marker.active && Number.isInteger(lease.previous_active_tab_id)) {
        let previous;
        try { previous = await chrome.tabs.get(lease.previous_active_tab_id); }
        catch (_) { /* The previously active tab may have closed. */ }
        if (previous && previous.id !== marker.id) {
            const current = await chrome.tabs.get(marker.id);
            if (previous.windowId === lease.window_id && current.windowId === lease.window_id &&
                current.active && exactIdentificationTab(current, lease))
                await chrome.tabs.update(previous.id, {active: true});
        }
    }
    const currentTabs = await chrome.tabs.query({windowId: lease.window_id});
    const current = currentTabs.find(tab => tab.id === marker.id);
    if (!exactIdentificationTab(current, lease))
        return {released: true};
    if (currentTabs.length <= 1 || current.pinned || (current.groupId ?? -1) >= 0)
        return {released: false, reason: 'Identification marker is the last tab, pinned or grouped'};
    let removalError = null;
    try { await chrome.tabs.remove(marker.id); } catch (error) { removalError = error.message; }
    const after = await chrome.windows.getAll({populate: true, windowTypes: ['normal', 'popup']});
    if (after.some(item => (item.tabs ?? []).some(tab => tab.id === marker.id)))
        return {released: false, reason: removalError ?? 'Chrome still has the identification marker'};
    return {released: true};
}

async function identifyWindow(payload) {
    return identificationTask(async () => {
        const windowId = Number(payload.window_id);
        const token = String(payload.token ?? '');
        if (!Number.isInteger(windowId) || !token)
            throw new Error('window_id and token are required');
        const before = await chrome.windows.get(windowId, {populate: true});
        const previousActiveTab = (workspaceContent(before).tabs ?? []).find(tab => tab.active);
        const leases = await identificationLeases();
        if (leases[token] || (before.tabs ?? []).some(hasIdentificationPage) ||
            Object.values(leases).some(item => ownedIdentification(item) && item.window_id === windowId))
            throw new Error('Window already has an identification lease; release it before identifying again');
        const lease = {kind: 'identification-lease-v1', window_id: windowId, token,
            marker_tab_id: null, previous_active_tab_id: previousActiveTab?.id ?? null,
            marker_url: `${IDENTIFY_PAGE}?token=${encodeURIComponent(token)}`,
            expires_at: Date.now() + IDENTIFICATION_LEASE_MS};
        leases[token] = lease;
        // Record intent first, so cancellation or a lost tabs.create reply can
        // still release this exact token without guessing a user's tab ID.
        await saveIdentificationLeases(leases);
        try {
            const marker = await chrome.tabs.create({windowId, url: lease.marker_url, active: true});
            if (!Number.isInteger(marker.id))
                throw new Error('Chrome did not create the identification tab in the requested window');
            lease.marker_tab_id = marker.id;
            if (marker.windowId !== windowId) {
                // Keep ownership of a misplaced marker without ever restoring
                // a previous-active ID from the originally requested window.
                lease.window_id = marker.windowId;
                lease.previous_active_tab_id = null;
                await saveIdentificationLeases(leases);
                throw new Error('Chrome did not create the identification tab in the requested window');
            }
            await saveIdentificationLeases(leases);
            for (let attempt = 0; attempt < 50; attempt += 1) {
                const current = await chrome.tabs.get(marker.id);
                if (exactIdentificationTab(current, lease) && (current.title ?? '').includes(token)) {
                    lease.expires_at = Date.now() + IDENTIFICATION_LEASE_MS;
                    await saveIdentificationLeases(leases);
                    return {window_id: windowId, marker_tab_id: marker.id,
                        previous_active_tab_id: lease.previous_active_tab_id, token, expires_at: lease.expires_at};
                }
                await new Promise(resolve => setTimeout(resolve, 20));
            }
            throw new Error('Chrome identification tab did not become ready');
        } catch (error) {
            try {
                if ((await removeOwnedIdentification(lease)).released)
                    delete leases[token];
            } finally {
                await saveIdentificationLeases(leases);
            }
            throw error;
        }
    });
}

async function releaseWindowIdentification(payload) {
    return identificationTask(async () => {
        if (!Number.isInteger(payload.window_id) || typeof payload.token !== 'string' || !payload.token)
            return {released: false, reason: 'Exact window and identification token are required'};
        const leases = await identificationLeases();
        let lease = leases[payload.token];
        if (lease && (!ownedIdentification(lease) || lease.window_id !== payload.window_id ||
            (Number.isInteger(payload.marker_tab_id) && lease.marker_tab_id !== payload.marker_tab_id)))
            return {released: false, reason: 'Identification lease does not match the requested marker'};
        if (!lease) {
            if (!Number.isInteger(payload.marker_tab_id))
                return {released: true};
            // Explicit legacy cleanup requires the exact returned token and tab.
            // Never trust an unrecorded previous-active ID to change selection.
            lease = {window_id: payload.window_id, marker_tab_id: payload.marker_tab_id,
                marker_url: `${IDENTIFY_PAGE}?token=${encodeURIComponent(payload.token)}`};
            const tabs = await chrome.tabs.query({windowId: payload.window_id});
            const tab = tabs.find(item => item.id === payload.marker_tab_id);
            if (tab && !exactIdentificationTab(tab, lease))
                return {released: false, reason: 'Identification token no longer matches that tab'};
        }
        let result;
        try { result = await removeOwnedIdentification(lease); }
        catch (error) { result = {released: false, reason: error.message}; }
        if (result.released)
            delete leases[payload.token];
        await saveIdentificationLeases(leases);
        return result;
    });
}

async function renewWindowIdentification(payload) {
    return identificationTask(async () => {
        const leases = await identificationLeases();
        const lease = leases[payload.token];
        if (!ownedIdentification(lease) || lease.window_id !== payload.window_id ||
            lease.marker_tab_id !== payload.marker_tab_id || lease.expires_at <= Date.now())
            throw new Error('Live matching identification lease is required for renewal');
        const tab = await chrome.tabs.get(lease.marker_tab_id);
        if (tab.windowId !== lease.window_id || !exactIdentificationTab(tab, lease))
            throw new Error('Identification marker changed before renewal');
        lease.expires_at = Date.now() + IDENTIFICATION_LEASE_MS;
        await saveIdentificationLeases(leases);
        return {renewed: true, expires_at: lease.expires_at};
    });
}

async function releaseExpiredIdentifications({automatic = false} = {}) {
    return identificationTask(async () => {
        const leases = await identificationLeases();
        let released = 0;
        const errors = [];
        for (const [token, lease] of Object.entries(leases)) {
            if (!ownedIdentification(lease) || lease.expires_at > Date.now())
                continue;
            if (automatic && lease.automatic_cleanup_expiry === lease.expires_at)
                continue;
            try {
                if (automatic) {
                    // Try once per expiry, including across worker restarts.
                    // Persistent errors remain visible for explicit cleanup;
                    // do not run an endless background mutation loop.
                    lease.automatic_cleanup_expiry = lease.expires_at;
                    await saveIdentificationLeases(leases);
                }
                const result = await removeOwnedIdentification(lease);
                if (result.released) {
                    delete leases[token];
                    released += 1;
                } else {
                    errors.push(result.reason);
                }
            } catch (error) { errors.push(error.message); }
        }
        await saveIdentificationLeases(leases);
        const windows = await chrome.windows.getAll({populate: true, windowTypes: ['normal', 'popup']});
        return {released, errors, ...await identificationStatus(windows, leases)};
    });
}

async function dispatchAction(message) {
    switch (message.action) {
    case 'ping': {
        const config = await configuration();
        const windows = await chrome.windows.getAll({populate: true, windowTypes: ['normal', 'popup']});
        return {
            profile: config.profile,
            protocol_version: PROTOCOL_VERSION,
            active_mutations: activeNativeMutations,
            ...await identificationStatus(windows),
            window_count: windows.length,
            build: {revision: BUILD_REVISION},
            activation_pending: activationPending,
            capabilities: [
                'capture',
                'list_windows',
                'restore_window',
                'finish_window',
                'identify_window',
                'release_window_identification',
                'workspace_switch',
                'installed_build_activation',
                'exact_capture_identity',
                'runtime_build',
                'native_mutation_status',
                'identification_lease_lifecycle',
            ],
        };
    }
    case 'capture':
        return captureBrowser(message.payload ?? {});
    case 'list_windows':
        return listBrowserWindows();
    case 'restore_window':
        return restoreWindow(message.payload ?? {});
    case 'finish_window':
        return finishWindow(message.payload ?? {});
    case 'prepare_workspace_window':
        return prepareWorkspaceWindow(message.payload ?? {});
    case 'cancel_workspace_window':
        return cancelWorkspaceWindow(message.payload ?? {});
    case 'identify_window':
        return identifyWindow(message.payload ?? {});
    case 'release_window_identification':
        return releaseWindowIdentification(message.payload ?? {});
    case 'release_expired_identifications':
        return releaseExpiredIdentifications(message.payload ?? {});
    case 'renew_window_identification':
        return renewWindowIdentification(message.payload ?? {});
    default:
        throw new Error(`Unknown wsctl action: ${message.action}`);
    }
}

async function dispatch(message) {
    const mutating = MUTATING_ACTIONS.has(message.action);
    if (mutating && activationPending && !['release_window_identification', 'release_expired_identifications',
        'renew_window_identification'].includes(message.action))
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
    // Reload clears session storage. Preserve every lease.
    const [stored, windows] = await Promise.all([
        chrome.storage.local.get('activationAttempt'),
        chrome.windows.getAll({populate: true, windowTypes: ['normal', 'popup']}),
    ]);
    if (port !== nativePort || activeNativeMutations ||
        windows.some(window => (window.tabs ?? []).some(tab =>
            (tab.pendingUrl ?? tab.url ?? '').startsWith(IDENTIFY_PAGE))))
        return;
    // local storage survives runtime.reload(), unlike session storage. A failed
    // reload must stay observable instead of repeatedly clearing the connection.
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
        scheduleIdentificationCleanup(await identificationLeases());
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
