# Terminals and conversations

A save holds the tmux sessions of a workspace, the Alacritty windows that show
them, and the Agent Deck dashboards in Alacritty or Kitty. It never holds a
command to run again: a restored pane is a shell in its saved directory or a
dashboard. See [the application rules](provider-contract.md).

## What the restore does

- A tmux session that is live is attached as it is. A missing one is created
  with its windows and panes in saved order, then gets its layout, names, labels,
  rename policies and active pane.
- The saved `@pane_label` is authoritative: the pane gets it as its label and as
  its first title. An unlabeled pane keeps its saved title. No global border
  format or title hook changes.
- Each saved terminal takes an Alacritty window that already shows its session or
  starts one, waits up to 60 s for it and asks the mover for one move.
- A session or window that does not open is a note, and the others go on.

wsctl owns the tmux layout. Turn off automatic restoring by tmux-resurrect and
tmux-continuum (`@continuum-restore 'off'`): `wsctl lifecycle` refuses to run next
to it. Their own saves do no harm.

The first session of a login starts the tmux server in a transient scope of its
own (`systemd-run --user --scope`, unit `wsctl-tmux-server-<suffix>`, slice
`app.slice`), so it outlives the restore service. Only without `systemd-run` does
the server start directly, with a diagnostic. When the scope fails, wsctl joins a
server that a terminal started meanwhile and accepts a session of the saved name
only if it carries the nonce that the same `new-session` invocation set.

A terminal that you open gets a temporary session, which never takes the name of
a session in the current saves, also of a parked workspace. If the saved names
cannot be read, the temporary name carries a per-launch suffix.

## Agent Deck

For each visible dashboard a save records the profile and the group filter of the
running Agent Deck process. It also records Agent Deck's list of conversations:
record ID, native UUID, tool, account label, group and whether the client is open.
The list tells which conversation belongs to which workspace; wsctl never starts
one. After the restore open the conversation from its dashboard. Agent Deck's
registry and the transcripts stay where they are.

A dashboard starts in the home directory, whatever directory the tab last had.
When it exits, its tab stays as a shell. Agent Deck keys a group by its path, so a
dashboard saved with a group that was renamed or deleted since exits at once;
start the dashboard of the new group in that tab and the next save records it.

A dashboard whose scope cannot be read keeps the content of the previous save,
and a note says so.

## Conversations

A save records which Codex or Claude conversation each pane shows, as an exact
`(provider, UUID)`. The restore does not use it. It is there for you to resume a
conversation by hand:

```sh
wsctl-codex-resume UUID
wsctl-claude-resume UUID
```

Each `(provider, UUID)` runs in at most one tmux pane. A resume command claims its
conversation in the runtime directory and checks every live pane first; a second
one prints the reason and leaves its pane as a shell. When the client exits, the
wrapper returns to the shell it was started from. `wsctl-codex-resume` takes one
startup lock per Codex data directory, waits for the mount of a directory on a
configured drive, and repeats only an early SQLite lock error, at most three
times.

### Claude identity

Claude uses `SessionStart` and `SessionEnd` command hooks to record and retire a
private pane receipt. The receipt binds the hook's UUID to the foreground Claude
process, its start time and terminal. Bare `claude`, terminal titles, recent
files and working directories are insufficient. The managed user settings owner
must register the installed `wsctl-claude-hook` executable for both events:

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "<installed wsctl-claude-hook path>", "args": ["start"], "timeout": 5}]}],
    "SessionEnd": [{"hooks": [{"type": "command", "command": "<installed wsctl-claude-hook path>", "args": ["end"], "timeout": 5}]}]
  }
}
```

Merge these entries into the owner-managed Claude settings. Install the matching wsctl
release before registration; keep permissions and model settings unchanged.
Claude processes started before registration remain
unresolved until Claude emits another `SessionStart`, and so does a new
conversation without a valid persisted transcript.

[Claude CLI reference](https://code.claude.com/docs/en/cli-reference) and
[hook reference](https://code.claude.com/docs/en/hooks#sessionstart) describe the
exact resume and lifecycle events.

### Codex identity

A rollout file that the pane's own process holds open, or an explicit `codex
resume UUID`, supplies the identity. The files of a shared background server do
not identify a terminal, and neither do working directories, names or times. An
unknown conversation is saved as unknown.

For supported fresh native clients, configure the global CLI:

```toml
[tui]
terminal_title = ["thread-id"]
```

Merge this key into an existing `[tui]` section. It changes terminal titles only.
Use `@pane_label` for human-readable pane borders. Permissions, model selection
and reasoning settings remain inherited from the global configuration.

[CLI configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference)

The adapter requires a live foreground client, composer, explicit thread-ID
title mode, a unique full UUID in the loaded catalog and that exact thread's
creation timestamp. It rechecks process and title stability. `/new`
can then replace an obsolete argv identity without guessing from nearby files.
Unrelated global configuration edits and project settings do not invalidate a
native title. Project title/profile overrides still refuse identification.

This is a deliberately narrow adapter, verified with native CLI 0.160.0 and
0.160.1. Project title overrides, profile or managed overrides, `-C`/`--cd`, older
picker-resumed threads, missing database metadata, clipped composers and ambiguous
title prefixes remain unsupported.

```sh
python3 scripts/test-codex-title-live.py --codex /path/to/native/codex
```

This check uses a private tmux socket, a temporary CLI home and a loopback
provider that rejects synthetic requests. It calls no model or account service.

## Tab environment, identity and titles

- Every tmux command that wsctl issues through `restore.run` or
  `tmux_server.new_session`, except a short list of read-only ones (`list-*`,
  `display-message`, `show-*`, `has-session`, `capture-pane`), runs as
  a client with the server environment (`tmux_server.client_environment`). The
  list is an allow list because a command that runs other commands (`if-shell`,
  `run-shell`, `source-file`) can create a pane too, and a deny list of
  creating verbs would miss it. tmux 3.4 gives a pane started by a detached
  client that client's `PATH`, and `-e PATH=...` does not override it. Panes,
  dashboards and the Agent Deck tmux server therefore never inherit a release
  or checkout directory from the wsctl process. The helpers of `tmux_names.py`
  call tmux directly with the caller's environment; they only read and set
  options and pane titles and never start a process.
- The environment is the user manager's, read once per 30 seconds (a failed
  read too, so an unreachable manager costs its timeout once). `TMUX` and
  `TMUX_TMPDIR` come from the caller only, never from the manager. Without the
  manager, the environment of the restore service is used after every `bin`
  directory of the launcher and the `~/.local/bin` behind it are removed.
- Conversation tabs run `wsctl-*-resume`, `claude` and `codex` by name from
  the pane's `PATH`. The owner therefore keeps those commands in
  `~/.local/bin` (symlinks are fine). wsctl puts that directory in front when
  the PATH lacks it, but only if it exists, is not world-writable and belongs
  to the user or root. A command installed elsewhere must be on the user
  manager's `PATH` (`systemctl --user import-environment PATH` or the
  environment generator); wsctl never adds a release or checkout directory.
- `bin/alacritty-tmux-session` creates its temporary session with
  `env PATH=<cleaned PATH> tmux new-session`: it removes its own checkout `bin`,
  `WSCTL_BIN_DIR` and the `~/.local/bin` entry that directly follows them, and
  leaves every other entry as it is. It does not read the user manager and does
  not add `~/.local/bin`, so the user's own `PATH` decides what the shell finds.
  The window title is the session name with `dynamic_title=true`.
- A shell tab that published `@wsctl_tab` (32 lowercase hexadecimal
  characters) is saved as the pane field `tab_id` and restored as
  `env WSCTL_TAB_ID=<id> <shell>`: the pane process is the shell and the ID is
  in its own environment only. It is never set with `new-session -e`, which would
  put it in the session environment for all later tabs. A duplicate ID, which a
  pane started from inside a tab inherits, stays with the pane whose process
  started first. The field is additive, so the checkpoint schema stays at 7;
  an older writer drops it and the shell creates a new ID.
- Alacritty is launched with the session name as its title and
  `window.dynamic_title=true`, so tmux (`set-titles '#S'`) keeps the title
  current. The new window is found by a random receipt in the environment of
  that launch (`workspace_launch_matches`), never by title, then pinned by
  window ID and PID.

## Test isolation

`scripts/run-tests.py` gives every run a private `TMUX_TMPDIR` and loads
`tests/guard/sitecustomize.py` in each Python process of the run. The guard
raises `RuntimeError` for a tmux client whose environment lacks that directory,
when the client is started through `subprocess`, `os.system`, `os.exec*` or
`os.posix_spawn*`, with `tmux` as an argv element, behind `env` or
`systemd-run`, or in an `sh -c` string. It is a safety net, not a proof. Known
bypasses: `os.spawn*`, a tmux reached through a differently named link or
script, a shell script that runs tmux inside a file, a child that does not
load the guard (a process started with `env -i`, `python -I` or another
interpreter), and calls through `ctypes`. A test that replaces `os.environ`
must keep `TMUX_TMPDIR`.
