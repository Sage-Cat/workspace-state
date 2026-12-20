"""Guest-side normal logout/login witness, appended to lifecycle_matrix_witness.py."""

import sys
from xml.etree import ElementTree


RESTORE_UNIT = "wsctl-lifecycle-restore.service"
CHECKPOINT_TIMER = "wsctl-lifecycle-checkpoint.timer"


def properties(command, fields):
    proc = subprocess.run([*command, *[f"--property={key}" for key in fields]],
                          capture_output=True, text=True, timeout=10)
    require(proc.returncode == 0, f"{command[0]} observation failed")
    values = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    require(set(fields) <= values.keys(), f"{command[0]} returned incomplete properties")
    return values


def sessions():
    proc = subprocess.run(["loginctl", "list-sessions", "--no-legend", "--no-pager"],
                          capture_output=True, text=True, timeout=10)
    require(proc.returncode == 0, "login session inventory unavailable")
    fields = ("Name", "Seat", "Active", "Remote", "Type", "Class", "State", "Service")
    result = []
    for line in proc.stdout.splitlines():
        identifier = line.split()[0]
        try:
            row = properties(["loginctl", "show-session", identifier], fields)
        except MatrixFailure:
            # A session may disappear between list and show. Never mistake a
            # failed observation for absence of a graphical session.
            raise
        result.append({"id": identifier, **row})
    return result


def graphical_users(rows):
    return [row for row in rows if row["Seat"] and row["Class"] != "greeter"]


def active_login(rows, username):
    attached = graphical_users(rows)
    require(all(row["Name"] == username and row["Seat"] == "seat0" and row["Remote"] == "no"
                for row in attached), "another user or seat is present in the disposable VM")
    require(len(attached) <= 1, "multiple graphical user sessions")
    if not attached:
        return None
    row = attached[0]
    if row["Active"] != "yes" or row["State"] != "active":
        return None
    require(row["Type"] == "wayland" and row["Class"] == "user", "expected a native Wayland login")
    return row


def restore_properties():
    return properties(["systemctl", "--user", "show", RESTORE_UNIT],
                      ("InvocationID", "ActiveState", "SubState", "Result", "ExecMainStatus"))


def restore_success(state):
    token = state["InvocationID"]
    return (len(token) == 32 and all(char in "0123456789abcdef" for char in token)
            and any(char != "0" for char in token)
            and state["ActiveState"] == "active" and state["SubState"] == "exited"
            and state["Result"] == "success" and state["ExecMainStatus"] == "0")


def timer_active():
    return properties(["systemctl", "--user", "show", CHECKPOINT_TIMER],
                      ("ActiveState",))["ActiveState"] == "active"


def verify_persisted_monitors(path, expected):
    """A matching live layout alone does not survive a new Mutter session."""
    if expected is None:
        return
    try:
        root = ElementTree.parse(path).getroot()
    except (OSError, ElementTree.ParseError) as error:
        raise MatrixFailure("fixture monitors.xml is missing, unreadable or malformed") from error
    require(root.tag == "monitors" and root.get("version") == "2", "invalid fixture monitors.xml schema")
    # WinCtl reports logical geometry; Mutter persists the physical mode.
    target = {(row["connector"], row["x"], row["y"], row["scale"], row["primary"],
               row["width"] * row["scale"], row["height"] * row["scale"]) for row in expected}
    matches = 0
    for configuration in root.findall("configuration"):
        if configuration.findtext("layoutmode", "logical") != "logical":
            continue
        logical = configuration.findall("logicalmonitor")
        if len(logical) != len(expected) or any(len(row.findall("monitor")) != 1 for row in logical):
            continue
        try:
            layout = set()
            for row in logical:
                primary = row.findtext("primary", "no")
                require(primary in {"yes", "no"}, "invalid primary flag in fixture monitors.xml")
                width = int(row.findtext("monitor/mode/width"))
                height = int(row.findtext("monitor/mode/height"))
                rotation = row.findtext("transform/rotation", "normal")
                if rotation in {"left", "right"}:
                    width, height = height, width
                layout.add((row.findtext("monitor/monitorspec/connector"), int(row.findtext("x")),
                            int(row.findtext("y")), float(row.findtext("scale")), primary == "yes", width, height))
        except (TypeError, ValueError) as error:
            raise MatrixFailure("invalid monitor geometry or scale in fixture monitors.xml") from error
        matches += int(layout == target)
    require(matches == 1, "fixture monitors.xml must contain exactly one matching persisted logical monitor layout")


def command_ok(command, timeout, detail):
    proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    require(proc.returncode == 0, detail)


def wait_login(args, old, event_timeout):
    deadline = time.monotonic() + event_timeout
    gone_at = None
    restarted = False
    while time.monotonic() < deadline:
        try:
            rows = sessions()
        except MatrixFailure:
            # logind may remove an object while it is being inspected; retry
            # the complete inventory instead of assuming any seat is free.
            time.sleep(0.5)
            continue
        if any(row["id"] == old["id"] for row in rows):
            time.sleep(0.5)
            continue
        if gone_at is None:
            gone_at = time.monotonic()
            event("logout-complete")
        login = active_login(rows, args.expect_user)
        if login is not None:
            return login, restarted
        if args.autologin and not restarted and not graphical_users(rows) and time.monotonic() - gone_at >= 15:
            # The previous login must have actually disappeared. Recheck the
            # target and complete seat inventory immediately before touching GDM.
            require(old["Service"] == "gdm-autologin", "old login was not configured for GDM autologin")
            require(guest_guard(args, require_graphical=False) == args.expected_release, "release changed before GDM restart")
            rows = sessions()
            if not graphical_users(rows) and all(row["id"] != old["id"] for row in rows):
                command_ok(["sudo", "-n", "systemctl", "restart", "gdm3"], 45,
                           "could not restart disposable guest GDM")
                restarted = True
                event("autologin-restart")
        time.sleep(0.5)
    raise MatrixFailure("new native Wayland login did not become active before timeout")


def wait_restore(args, old_invocation, event_timeout):
    deadline = time.monotonic() + event_timeout
    while time.monotonic() < deadline:
        try:
            state = restore_properties()
        except MatrixFailure:
            time.sleep(1)
            continue
        if state["InvocationID"] != old_invocation and state["InvocationID"]:
            require(state["ActiveState"] != "failed", "new login restore service failed")
            if restore_success(state):
                require(timer_active(), "checkpoint timer did not resume after login")
                require(guest_guard(args) == args.expected_release, "release changed during login")
                return
        time.sleep(1)
    raise MatrixFailure("new login restore service did not complete successfully before timeout")


class ReloginMatrix(Matrix):
    def check_tmux(self, expected, actual, key):
        # A normal logout is allowed to replace application and tmux processes.
        # Exact session semantics remain mandatory across the new Shell epoch.
        previous = {item["name"]: item for item in expected["sessions"]}
        current = {item["name"]: item for item in actual["sessions"]}
        require(set(previous) == set(current), f"{key}: tmux session inventory changed")
        for identifier, saved in previous.items():
            require(self.restore._session_fingerprint(saved) == self.restore._session_fingerprint(current[identifier]),
                    f"{key}: tmux layout/content changed across login")


def execute_relogin(args, manifest):
    release = guest_guard(args)
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    require(runtime.stat().st_uid == os.getuid(), "invalid guest runtime directory")
    lock = os.open(runtime / "workspace-lifecycle-matrix.lock",
                   os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(lock)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                "invalid integration lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise MatrixFailure("another lifecycle integration test is running") from error

        old = active_login(sessions(), args.expect_user)
        require(old is not None, "no active fixture Wayland login")
        before_service = restore_properties()
        require(restore_success(before_service) and timer_active(),
                "initial lifecycle restore or checkpoint timer is not healthy")
        initial_matrix = Matrix(manifest, args.command_timeout, release=release)
        initial = initial_matrix.preflight(args.initial_profile)
        targets = initial_matrix.config.profiles[initial]
        archives, live, _, original_shell = initial_matrix.observe(targets, profile=initial)
        old_epoch = original_shell["enable_epoch"]
        require(active_login(sessions(), args.expect_user) == old, "fixture graphical session changed during capture")

        initial_matrix.check_config()
        verify_persisted_monitors(Path.home() / ".config" / "monitors.xml", manifest.get("monitors"))
        event("logout-request", profile=initial)
        command_ok(["gnome-session-quit", "--logout", "--no-prompt"], 15,
                   "normal GNOME logout request failed")
        new, restarted = wait_login(args, old, args.login_timeout)
        require(new["id"] != old["id"], "old graphical session was reused")
        event("login-active", autologin_restart=restarted)
        wait_restore(args, before_service["InvocationID"], args.restore_timeout)
        require(active_login(sessions(), args.expect_user) == new, "new graphical session changed during restore")

        matrix = ReloginMatrix(manifest, args.command_timeout, release=release)
        require(matrix.boot == initial_matrix.boot, "guest rebooted during login-only test")
        require(matrix.config_digest == initial_matrix.config_digest, "fixture configuration changed during login")
        require(matrix.state_targets() == (initial, targets), "initial profile was not restored after login")
        matrix.archives = archives
        current_archives, actual, _, shell = matrix.observe(targets, profile=initial)
        require(shell["enable_epoch"] != old_epoch, "new Shell epoch was not observed")
        matrix.epoch = shell["enable_epoch"]
        matrix.native_revision = shell.get("build", {}).get("revision")
        require(matrix.native_revision == release, "new graphical revision differs from tested release")
        restored = saved = 0
        for key in manifest["workspaces"]:
            expected = live.get(key, archives[key])
            saved += matrix.check_archive(expected, current_archives[key], key)
            if key in actual:
                restored += matrix.check_live(expected, actual[key], shell, key, retained=False)
        matrix.validate_states(targets, profile=initial)
        require(timer_active(), "checkpoint timer stopped after verification")
        require(active_login(sessions(), args.expect_user) == new, "graphical session changed during verification")
        event("complete", profile=initial, release=release, relogin_cases=1, live=restored,
              saved=saved, same_boot=True, new_shell_epoch=True, new_restore_invocation=True,
              new_session=True, checkpoint_timer_active=True,
              autologin_restart=restarted)
    finally:
        os.close(lock)


def relogin_main():
    args = argparse.Namespace(**json.loads(sys.argv[1]))
    manifest = json.loads(sys.argv[2])
    os.umask(0o077)
    try:
        require(args.relogin is True, "real guest relogin was not authorized")
        execute_relogin(args, manifest)
    except MatrixFailure as error:
        event("failed", reason=str(error))
        return 1
    except subprocess.TimeoutExpired:
        event("failed", reason="guest relogin command timed out")
        return 1
    except Exception as error:
        event("failed", reason=f"unexpected guest exception: {type(error).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(relogin_main())
