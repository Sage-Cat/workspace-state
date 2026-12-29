"""Launch one exact saved Claude conversation."""
from __future__ import annotations

import os
import sys

from .capture import UUID_RE
from . import conversation_guard


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1 or not UUID_RE.fullmatch(arguments[0]):
        print("wsctl: expected Claude UUID", file=sys.stderr)
        return 2
    claimed = False
    try:
        # One client per conversation. Exec keeps this process ID, so the
        # claim lasts for exactly as long as the Claude client runs.
        if not conversation_guard.claim("claude", arguments[0]):
            print(conversation_guard.refuse_message("claude", arguments[0], None), flush=True)
            return 0
        claimed = True
        location = conversation_guard.running_elsewhere(
            "claude", arguments[0], exclude_pane=os.environ.get("TMUX_PANE", ""))
        if location is not None:
            print(conversation_guard.refuse_message("claude", arguments[0], location), flush=True)
            return 0
        os.execvp("claude", ["claude", "--resume", arguments[0]])
    except (OSError, ValueError) as error:
        print(f"wsctl: Claude startup refused: {error}", file=sys.stderr)
        return 2
    finally:
        # Reached only when exec did not happen: the client never started.
        if claimed:
            try:
                conversation_guard.release("claude", arguments[0])
            except OSError:
                pass  # The claim names this process and ends with it anyway.


if __name__ == "__main__":
    raise SystemExit(main())
