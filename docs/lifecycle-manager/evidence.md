# Technical feasibility evidence

Systemd resource control documentation states that CPU weights divide CPU time relative to siblings in a slice, requires unified cgroup controllers, and can be affected by ancestor delegation. See [systemd.resource-control](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html). Transient services/scopes and their slice assignment are described in [systemd-run](https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html). Kernel [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html) documents controller delegation, `cgroup.events` population and accounting files. A successful [Gio.AppInfo launch](https://docs.gtk.org/gio/method.AppInfo.launch.html) does not establish that the intended application actually started.

Disposable local feasibility probe on Ubuntu 24.04 systemd 255 (one unique unit and a dedicated slice, a naturally expiring `sleep 4` process; only the empty test slice subsequently removed): user manager reported CPUWeight=35 and IOWeight=35; kernel cgroup contained `cpu.weight=35`, `cgroup.events` populated=1 and `memory.current=524288`. The I/O controller files `io.weight` and `io.stat` were absent despite the systemd property value. After the process naturally ended systemd reported inactive and its cgroup disappeared. These observations establish CPU weight and memory accounting, not throughput, latency, actual GPU/VRAM, or I/O enforcement on arbitrary hosts. Check effective cgroup files / controller availability and publish unsupported when unavailable.

The existing isolated headless GNOME 46 test uses private HOME, session bus, tmux socket, test-only extension, and three virtual monitors. Baseline source tests passed with umask 022; a test initially failed under inherited umask 077 because a requested 0755 fixture directory became 0700. Native legacy Off/On integration verified archive capture, exact-close refusal for stale epoch, restore suppression, checkpoint preservation, neighbor placement preservation and terminal client reattachment. It establishes baseline legacy behavior; the newer lifecycle cases below cover permanent slots and recovery.

Use the code, not the existence of a setting, to establish ownership. No arbitrary process termination, real desktop shutdown or live application migration is required for source testing.

The new runtime adapter was also exercised against a unique real user service running an explicitly stateless synthetic process (`sleep`), separately from the desktop. The adapter verified the launch invocation, observed a populated cgroup with 258048 bytes of accounted memory, verified both background and active CPU weights, reported I/O unsupported, and gracefully stopped the fixture. The service cgroup disappeared and was observed unpopulated. The empty synthetic slice was removed. This demonstrates measured resource release for an owned process only. GPU/VRAM and shared process attribution remain unverified.

The extended native GNOME fixture also verified the lifecycle's permanent slot list through Parked, explicit repark, checkpoint and fresh login-worker invocation, restored Calculator window/monitor/state with the same unrelated window and tmux pane process, and verified Background→Active without duplicate launch. The fixture uses an isolated mock systemd launch bridge; actual resource control evidence comes from the separate disposable service above.

## Integrated validation and current limits

- The private headless GNOME switch suite passed 12 cases, including two
  intentional process interruptions immediately after close and restore,
  a repeated checkpoint and park, and exact-once reconciliation. The placement
  suite passed six cases. The Login HUD suite passed 22 cases, with a gated
  asynchronous profile command and a measured D-Bus response during the wait.
- The native adapter fixture passed three cases on three virtual displays.
  Actual VSCodium refused dirty work, cold-restored a saved project and text
  editor, and verified placement. Actual Kitty with a synthetic Agent Deck
  native fixture required manual close, then restored the exact dashboard
  without duplication. The launch bridge is test-local.
- A separate real QEMU/KVM Ubuntu 24.04 guest on a copy-on-write disk validated
  immutable candidate installation, a real guest power-off with QMP SHUTDOWN
  and EOF, a different boot ID, and native graphical login restoration.
  The active fixture window returned maximized on its intended physical output;
  the parked fixture had neither window nor populated managed cgroup; the
  background fixture received a new running invocation and verified CPU weight.
  Two park/activate cycles preserved all nine slots and the unrelated native
  window identity. A genuine GNOME logout and new login on the same boot also
  restored the active window and retained the background invocation. The final
  checkpoint recorded a successful 0.7-second capture before cold boot.

Current limitations: shared Chrome/browser, editor and terminal server processes
are not automatically stopped. A closed window does not prove GPU or memory
release for a shared app. Web form and authentication state are application-owned;
URL/tab recipes cannot verify arbitrary site-local drafts. Browser and editor
profile startup policy must be verified before opting into lifecycle. Kitty
requires manual dashboard closure. Uncertain same-boot provider launches are
fenced until exact observation or a new login resolves them; a missing monitor
requires reconnection or explicitly verified placement. A new external
restoration owner or a same-user systemd mutation racing an operation cannot be
atomically excluded by the compositor or manager APIs. The controller checks
known owners, exact invocation IDs, cgroup membership, and immediate before/after
evidence and leaves uncertain effects partial. GPU/VRAM and I/O throughput
attribution, arbitrary browser site contents, real agent conversations and
full-workload latency remain unverified.
