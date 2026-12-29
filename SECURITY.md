# Security policy

## Reporting

Use GitHub private vulnerability reporting for flaws that could start an
unintended command, end an application that wsctl must not touch, let another user
read or change saves and settings, or block a normal GNOME shutdown. Include the
GNOME version and redacted user-journal excerpts.

## Local trust

Configuration, saves and runtime sockets belong to the logged-in user. Files that
name commands or windows must be owned by that user and not be writable by group
or others; wsctl refuses other ones. Commands are passed as an exact argv array,
except the shell line that keeps a tmux tab open after its dashboard ends. The
project makes no network requests of its own and never reads cloud-drive
credentials. Saves contain page addresses and paths; do not publish them.

The shutdown client holds a logind delay lock for the bounded final save. It never
blocks or cancels a power-off. Root or a privileged forced shutdown can override
the lock; then the last timed save remains.
