// Loaded only by a temporary gnome-winctl copy in the private headless session.
import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const HUD_UUID = 'login-hud-headless-test@sagecat.local';
const LOGIN_KEY = 'b0b0000000000002';

function hud() {
    const instance = Main.extensionManager.lookup(HUD_UUID)?.stateObj;
    if (!instance)
        throw new Error('Temporary HUD has not loaded');
    return instance;
}

function progressGeometry(track) {
    if (!track?.get_stage() || !track.has_allocation())
        return null;
    const fill = track.get_first_child();
    if (!fill?.has_allocation())
        return null;
    return {trackWidth: track.width, fillWidth: fill.get_transformed_size()[0],
            leftOffset: fill.get_transformed_position()[0] - track.get_transformed_position()[0]};
}

function manageSnapshot(instance) {
    const menu = instance._workspaceSwitches;
    const manage = menu?._manage;
    if (!manage)
        return {open: false, job: Boolean(menu?._job)};
    const actorState = actor => ({label: actor.get_label?.() ?? actor.text ?? '',
        mapped: Boolean(actor.mapped), allocated: actor.has_allocation(), reactive: Boolean(actor.reactive),
        selected: actor.has_style_class_name?.('workspace-manage-chosen') ?? false});
    const labels = actor => {
        const children = actor.get_children?.() ?? [];
        return [...(actor instanceof St.Label ? [actorState(actor)] : []), ...children.flatMap(labels)];
    };
    return {
        open: manage.open, mapped: Boolean(manage.dialog.mapped),
        loading: Boolean(menu._listPending), job: Boolean(menu._job), message: manage.message.text,
        progress: manage.progressLabel.text, progressMapped: Boolean(manage.progressLabel.mapped),
        progressTrackMapped: Boolean(manage.track.mapped), progressFillScale: manage.fill.scale_x,
        lines: manage.report.get_children().map(label => ({style: label.style_class, text: label.text,
            mapped: Boolean(label.mapped), height: label.height})),
        reportViewHeight: manage.reportScroll.height, reportContentHeight: manage.report.vadjustment?.upper ?? 0,
        apply: actorState(manage.applyButton), profileControls: manage.profileControls?.map(({id, button, current}) =>
            ({id, ...actorState(button), current: Boolean(current?.mapped), accessibleName: button.accessible_name})) ?? [],
        profileMembers: manage.profileMembers ? labels(manage.profileMembers) : [],
        rows: manage.controls.map((control, index) => ({id: control.workspace.id ?? null,
            name: control.workspace.name, labels: labels(manage.rows.get_child_at_index(index)),
            slider: control.slider ? {...actorState(control.slider), value: control.slider.value,
                visible: Boolean(control.choices.visible), dragging: control.dragging,
                focused: global.stage.get_key_focus() === control.slider,
                accessibleName: control.slider.accessible_name} : null,
            choices: control.buttons?.map(({target, button}) => ({target, ...actorState(button)})) ?? []})),
    };
}

function clickManage(instance, fixture, request) {
    const menu = instance._workspaceSwitches;
    const manage = menu?._manage;
    let actor;
    if (request.control === 'apply')
        actor = manage?.applyButton;
    else if (request.control === 'close')
        actor = manage?.closeButton;
    else if (request.control === 'profile')
        actor = manage?.profileControls?.find(row => row.id === request.id)?.button;
    else if (request.control === 'choice')
        actor = manage?.controls.find(row => row.workspace.id === request.id)?.buttons?.find(
            row => row.target === request.target)?.button;
    if (!actor?.mapped || !actor.has_allocation() || !actor.reactive)
        throw new Error('Requested Manage control is not mapped, allocated and reactive');
    const [x, y] = actor.get_transformed_position();
    const [width, height] = actor.get_transformed_size();
    if (width <= 0 || height <= 0)
        throw new Error('Manage control has no usable allocation');
    fixture.pointer ??= Clutter.get_default_backend().get_default_seat().create_virtual_device(
        Clutter.InputDeviceType.POINTER_DEVICE);
    const now = GLib.get_monotonic_time();
    fixture.pointer.notify_absolute_motion(now, x + width / 2, y + height / 2);
    fixture.pointer.notify_button(now, Clutter.BUTTON_PRIMARY, Clutter.ButtonState.PRESSED);
    fixture.pointer.notify_button(now, Clutter.BUTTON_PRIMARY, Clutter.ButtonState.RELEASED);
}

function workspaceSlider(instance, request) {
    const slider = instance._workspaceSwitches?._manage?.controls.find(row => row.workspace.id === request.id)?.slider;
    if (!slider?.mapped || !slider.has_allocation() || !slider.reactive)
        throw new Error('Requested native slider is not mapped, allocated and reactive');
    return slider;
}

function pointerSlider(instance, fixture, request) {
    const slider = workspaceSlider(instance, request);
    const [x, y] = slider.get_transformed_position();
    const [width, height] = slider.get_transformed_size();
    if (width <= 0 || height <= 0 || !Number.isFinite(request.fraction) || request.fraction <= 0 || request.fraction >= 1)
        throw new Error('Invalid native slider pointer target');
    fixture.pointer ??= Clutter.get_default_backend().get_default_seat().create_virtual_device(
        Clutter.InputDeviceType.POINTER_DEVICE);
    const now = GLib.get_monotonic_time();
    fixture.pointer.notify_absolute_motion(now, x + width * request.fraction, y + height / 2);
    if (request.phase === 'begin' || request.phase === 'click')
        fixture.pointer.notify_button(now, Clutter.BUTTON_PRIMARY, Clutter.ButtonState.PRESSED);
    if (request.phase === 'end' || request.phase === 'click')
        fixture.pointer.notify_button(now, Clutter.BUTTON_PRIMARY, Clutter.ButtonState.RELEASED);
}

function keySlider(instance, fixture, request) {
    const slider = workspaceSlider(instance, request);
    slider.grab_key_focus();
    if (global.stage.get_key_focus() !== slider)
        throw new Error('Native slider did not acquire keyboard focus');
    const symbol = {Left: Clutter.KEY_Left, Right: Clutter.KEY_Right, Up: Clutter.KEY_Up,
        Down: Clutter.KEY_Down, Home: Clutter.KEY_Home, End: Clutter.KEY_End,
        Space: Clutter.KEY_space, Return: Clutter.KEY_Return}[request.key];
    if (symbol === undefined)
        throw new Error('Unsupported native slider key');
    fixture.keyboard ??= Clutter.get_default_backend().get_default_seat().create_virtual_device(
        Clutter.InputDeviceType.KEYBOARD_DEVICE);
    const now = GLib.get_monotonic_time();
    fixture.keyboard.notify_keyval(now, symbol, Clutter.KeyState.PRESSED);
    fixture.keyboard.notify_keyval(now, symbol, Clutter.KeyState.RELEASED);
}

function snapshot(instance, fixture) {
    const panel = instance._hud?._panel;
    const allocated = Boolean(panel?.get_stage() && panel.has_allocation());
    return {
        ready: !Main.layoutManager._startingUp,
        overviewVisible: Main.overview.visible,
        profileSpawnOverviewVisible: fixture.profileSpawnOverviewVisible ?? null,
        modalCount: Main.modalCount,
        baseline: fixture.baseline,
        visible: Boolean(instance._hud?.visible),
        mapped: Boolean(instance._hud?.mapped),
        reactive: Boolean(instance._hud?.reactive),
        focusLabel: global.stage.get_key_focus()?.get_label?.() ?? '',
        focusGroupRegistered: Boolean(panel && St.FocusManager.get_for_stage(global.stage).get_group(panel) === panel),
        startupAbortPending: Boolean(instance._startupAbortPending),
        startupAbortReceipt: instance._readProtocolFileSync(instance._startupAbortFile),
        dismissal: instance._readProtocolFileSync(instance._dismissedFile),
        statusIndicatorVisible: Boolean(instance._startupIndicator?.visible),
        actionLabels: instance._hud?._actions.get_children().map(actor => actor.get_label?.() ?? '') ?? [],
        operation: instance._lastGoodStatus?.operationId ?? null,
        context: instance._lastGoodStatus?.operationContext ?? null,
        panelMapped: Boolean(instance._hud?._panel?.mapped),
        panelWidth: allocated ? panel.width : 0,
        panelHeight: allocated ? panel.height : 0,
        overallProgress: progressGeometry(instance._hud?._overallProgressTrack),
        progressRows: instance._hud?._rows.get_children().map(row =>
            progressGeometry(row.get_children().find(child =>
                child.has_style_class_name?.('login-hud-progress-track')))).filter(Boolean) ?? [],
        stages: instance._lastGoodStatus?.stages.map(stage => ({id: stage.id, state: stage.state})) ?? [],
        titleText: instance._hud?._title?.text ?? null,
        overallText: instance._hud?._overall?.text ?? null,
        noticeText: instance._hud?._notice?.text ?? null,
        locked: Boolean(Main.sessionMode.isLocked),
        sessionMode: Main.sessionMode.currentMode,
        currentSessionId: instance._currentSessionId ?? null,
        currentEpochOwnsOld: fixture.oldEpoch ? instance._ownsEpoch(fixture.oldEpoch) : null,
        actorPresent: Boolean(instance._hud),
        workspaceManage: manageSnapshot(instance),
        workspacePanelLabel: instance._workspaceSwitches?._label?.text ?? null,
        workspacePanelIcon: instance._workspaceSwitches?._icon?.visible
            ? instance._workspaceSwitches._icon.style_class : null,
        hudNotes: instance._hud?._rows.get_children().flatMap(row => row.get_children())
            .filter(child => child.has_style_class_name?.('login-hud-note'))
            .map(child => ({text: child.text, mapped: Boolean(child.mapped), height: child.height})) ?? [],
        workspaceSlots: global.workspace_manager.get_n_workspaces(),
        workspaceNames: Array.from({length: global.workspace_manager.get_n_workspaces()},
            (_unused, index) => Meta.prefs_get_workspace_name(index)),
        uuid: instance.uuid,
        version: instance.metadata.version,
    };
}

export function hudControl(requestJson) {
    const request = JSON.parse(requestJson);
    const instance = hud();
    const fixture = this._hudFixture ??= {baseline: null};
    const directory = GLib.build_filenamev([GLib.get_user_runtime_dir(), 'workspace-state']);
    if (!GLib.get_user_runtime_dir().startsWith('/tmp/wsctl-hud-headless-') ||
        GLib.get_home_dir() !== GLib.build_filenamev([GLib.path_get_dirname(GLib.get_user_runtime_dir()), 'home']))
        throw new Error('HUD fixture refuses a non-private runtime or home');
    if (request.action === 'setup') {
        Main.overview.hide();
        if (request.workspaceLifecycle) {
            new Gio.Settings({schema_id: 'org.gnome.mutter'}).set_boolean('dynamic-workspaces', false);
            const settings = new Gio.Settings({schema_id: 'org.gnome.desktop.wm.preferences'});
            settings.set_int('num-workspaces', 3);
            settings.set_strv('workspace-names', ['Alpha', 'Bravo', 'Charlie']);
            while (global.workspace_manager.get_n_workspaces() < 3)
                global.workspace_manager.append_new_workspace(false, global.get_current_time());
        }
        fixture.baseline = Main.modalCount;
        GLib.mkdir_with_parents(directory, 0o700);
        // The HUD resolves its own session id from the private bus's
        // org.gnome.SessionManager owner. The session id and the login key
        // differ here, as they can in a real login.
        fixture.sessionId = request.sessionId;
        GLib.file_set_contents(GLib.build_filenamev([directory, 'login-generation']), fixture.sessionId);
        GLib.file_set_contents(GLib.build_filenamev([directory, 'login-key']), LOGIN_KEY);
    } else if (request.action === 'publish') {
        const now = new Date().toISOString();
        // Startup is the only presented mode; any other mode is written
        // verbatim so a test can prove the HUD ignores it.
        const mode = request.mode ?? 'startup';
        const context = request.context ?? {
            boot_id: instance._bootId, login_generation: fixture.sessionId,
            operation_id: request.operation, mode, attempt: 1,
            deadline: GLib.get_monotonic_time() / 1000000 + 90,
        };
        const status = {
            schema_version: 1, mode, session_id: request.statusSessionId ?? fixture.sessionId, login_key: LOGIN_KEY,
            show_startup_hud: mode === 'startup',
            operation_id: request.operation, operation_context: context,
            operation_state: request.operationState ?? (request.cancelled ? 'cancelled'
                : request.state === 'ready' ? 'completed' : request.state === 'failed' ? 'failed' : 'running'),
            cancelled: request.cancelled === true,
            started_at: request.startedAt ?? now, updated_at: now,
            overall_state: request.state, overall_message: 'Disposable HUD integration fixture',
            error_log_path: GLib.build_filenamev([directory, 'fixture.log']),
            stages: request.stages ?? Array.from({length: request.stageCount ?? 1}, (_unused, index) => ({
                id: index === 0 ? 'workspace-save' : `fixture-stage-${index}`,
                label: `Disposable checkpoint ${index + 1}`, state: request.state,
                message: 'No real checkpoint is performed',
            })),
        };
        instance._writeProtocolFile(instance._statusFile, 'fixture-status', status);
        instance._loadStatus();
        fixture.lastStatus = status;
        return JSON.stringify({published: true, context, startedAt: status.started_at});
    } else if (request.action === 'startup-abort') {
        const original = instance._writeProtocolFile;
        if (request.failWrite)
            instance._writeProtocolFile = function (...args) {
                if (args[1] === 'startup-abort')
                    throw new Error('Injected private startup cancellation write failure');
                return original.apply(this, args);
            };
        try {
            instance._hud._actions.get_children().find(actor =>
                actor.get_label?.().startsWith('Abort')).emit('clicked', 1);
        } finally {
            instance._writeProtocolFile = original;
        }
    } else if (request.action === 'screenshot') {
        const stream = Gio.File.new_for_path(request.path).replace(null, false, Gio.FileCreateFlags.NONE, null);
        new Shell.Screenshot().screenshot(false, stream, (shot, result) => {
            shot.screenshot_finish(result);
            stream.close(null);
            GLib.file_set_contents(`${request.path}.done`, 'done');
        });
    } else if (request.action === 'workspace-overview') {
        Main.overview.show();
    } else if (request.action === 'workspace-manage') {
        // Open the actual ModalDialog through its native menu item. The
        // rendering and asynchronous request are owned by the candidate code.
        const menu = instance._workspaceSwitches._button.menu;
        menu.open();
        const item = menu._getMenuItems().find(child => child.label?.text === 'Manage…');
        if (!item)
            throw new Error('Native Manage menu item not found');
        item.activate(null);
    } else if (request.action === 'workspace-click') {
        clickManage(instance, fixture, request);
    } else if (request.action === 'workspace-slider-pointer') {
        pointerSlider(instance, fixture, request);
    } else if (request.action === 'workspace-slider-key') {
        keySlider(instance, fixture, request);
    } else if (request.action === 'workspace-slider-accessible') {
        const slider = instance._workspaceSwitches._manage?.controls.find(row => row.workspace.id === request.id)?.slider;
        if (!slider?.mapped || !slider.reactive)
            throw new Error('Native slider is unavailable');
        slider.get_accessible().emit('set-current-value', request.value);
    } else if (request.action === 'workspace-slider-close-during-drag') {
        const menu = instance._workspaceSwitches;
        const control = menu._manage?.controls.find(row => row.dragging);
        if (!control)
            throw new Error('No native slider drag to cancel');
        menu._hideManage();
        fixture.cancelledSlider = control;
        return JSON.stringify({dragging: control.dragging, grab: Boolean(control.slider._grab),
            value: control.slider.value, touched: [...menu._edits.keys()], desired: control.workspace.desired});
    } else if (request.action === 'workspace-slider-release-after-close') {
        const menu = instance._workspaceSwitches;
        const control = fixture.cancelledSlider;
        if (!control)
            throw new Error('No cancelled slider to observe');
        fixture.pointer.notify_button(GLib.get_monotonic_time(), Clutter.BUTTON_PRIMARY, Clutter.ButtonState.RELEASED);
        return JSON.stringify({dragging: control.dragging, grab: Boolean(control.slider._grab),
            value: control.slider.value, touched: [...menu._edits.keys()], desired: control.workspace.desired});
    } else if (request.action === 'native-key') {
        fixture.keyboard ??= Clutter.get_default_backend().get_default_seat().create_virtual_device(
            Clutter.InputDeviceType.KEYBOARD_DEVICE);
        const symbol = {Tab: Clutter.KEY_Tab, Escape: Clutter.KEY_Escape}[request.key] ?? Clutter.KEY_Return;
        fixture.keyboard.notify_keyval(GLib.get_monotonic_time(), symbol, Clutter.KeyState.PRESSED);
        fixture.keyboard.notify_keyval(GLib.get_monotonic_time(), symbol, Clutter.KeyState.RELEASED);
    } else if (request.action === 'background') {
        instance._hud._actions.get_children().find(actor =>
            actor.get_label?.() === 'Run in background').emit('clicked', 1);
    } else if (request.action === 'reopen-startup') {
        instance._startupIndicator.emit('button-press-event', null);
    } else if (request.action === 'layout') {
        instance._hud.setWorkArea(request.workArea, request.scaleFactor ?? 1);
    } else if (request.action === 'dismiss') {
        const began = GLib.get_monotonic_time();
        instance._dismissHud();
        return JSON.stringify({...snapshot(instance, fixture),
            elapsedMs: (GLib.get_monotonic_time() - began) / 1000});
    } else if (request.action === 'enter-lock-mode') {
        if (Main.sessionMode.currentMode !== 'unlock-dialog') {
            Main.sessionMode.pushMode('unlock-dialog');
            fixture.pushedUnlockMode = true;
        }
        if (fixture.lockModeTimer)
            GLib.Source.remove(fixture.lockModeTimer);
        // Restore the private Shell to user mode even if the test driver exits
        // or a later assertion fails before it can issue leave-lock-mode.
        fixture.lockModeTimer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 5, () => {
            fixture.lockModeTimer = 0;
            if (fixture.pushedUnlockMode && Main.sessionMode.currentMode === 'unlock-dialog')
                Main.sessionMode.popMode('unlock-dialog');
            fixture.pushedUnlockMode = false;
            return GLib.SOURCE_REMOVE;
        });
    } else if (request.action === 'leave-lock-mode') {
        if (fixture.lockModeTimer) {
            GLib.Source.remove(fixture.lockModeTimer);
            fixture.lockModeTimer = 0;
        }
        if (fixture.pushedUnlockMode && Main.sessionMode.currentMode === 'unlock-dialog')
            Main.sessionMode.popMode('unlock-dialog');
        fixture.pushedUnlockMode = false;
    } else if (request.action === 'disable-pending') {
        fixture.oldEpoch = instance._enableEpoch;
        instance._loadStatus(); // Queue genuine Gio I/O, then invalidate its epoch.
        instance.disable();
    } else if (request.action === 'enable') {
        instance.enable();
        instance._loadStatus();
    } else if (request.action !== 'state') {
        throw new Error('Unknown HUD test action');
    }
    return JSON.stringify(snapshot(instance, fixture));
}
