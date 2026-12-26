"""Application fixture; run only inside run_headless.py's private compositor."""
import os
from pathlib import Path
import sys

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gio, Gtk

if os.environ.get('WAYLAND_DISPLAY') != 'wsctl-integration' or not str(Path(os.environ['XDG_RUNTIME_DIR'])).startswith('/tmp/wsctl-headless-'):
    raise SystemExit('refusing to launch the fixture outside the isolated desktop')

external = os.environ.get('WSCTL_FIXTURE_EXTERNAL') == '1'
app_id = 'org.sagecat.ExternalIntegration' if external else 'org.sagecat.WorkspaceIntegration'
app_id = os.environ.get('WSCTL_FIXTURE_APP', app_id)
title = 'External integration fixture' if external else 'Workspace integration fixture'
title = os.environ.get('WSCTL_FIXTURE_TITLE', title)
application = Gtk.Application(application_id=app_id, flags=Gio.ApplicationFlags.NON_UNIQUE)


count = int(os.environ.get('WSCTL_FIXTURE_WINDOWS', '0'))
stays = os.environ.get('WSCTL_FIXTURE_STAYS') == '1'


def activate(app):
    # Several windows are told apart by a number; a single one keeps the plain title.
    for name in [f'{title} {number}' for number in range(1, count + 1)] or [title]:
        window = Gtk.ApplicationWindow(application=app, title=name)
        window.set_default_size(400, 300)
        window.add(Gtk.Label(label='Private headless workspace integration fixture'))
        if stays:
            window.connect('delete-event', lambda *_: True)
        window.show_all()


application.connect('activate', activate)
raise SystemExit(application.run(sys.argv))
