#!/usr/bin/env python3
"""Exercise the installed Manage dialog via QMP in a disposable GNOME guest.

The visual oracle is intentionally bound to the English light Ubuntu theme,
two-column HUD layout, and equally sized horizontal virtual monitors. It fails
if those fixture conditions change. OCR cannot substitute for the backend and
native application witnesses; both are required after real Apply.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import shlex
import socket
import subprocess
import time
from pathlib import Path

from PIL import Image, ImageOps


class ObservationError(RuntimeError):
    """A required visual or backend observation could not be established."""


def require(condition, message):
    if not condition:
        raise ObservationError(message)


def merge_runs(values, gap=3, minimum=1):
    """Return inclusive intervals, joining small text/antialiasing gaps."""
    runs = []
    for value in values:
        if runs and value <= runs[-1][1] + gap + 1:
            runs[-1][1] = value
        else:
            runs.append([value, value])
    return [(start, end) for start, end in runs if end - start + 1 >= minimum]


def ocr(image, *, psm=7, words=False, threshold=None):
    gray = image.convert("L")
    if threshold is not None:
        gray = gray.point(lambda pixel: 0 if pixel < threshold else 255)
        ink = ImageOps.invert(gray).getbbox()
        if ink is None:
            return ""
        gray = gray.crop(ink)
    scale = 3
    gray = gray.resize((gray.width * scale, gray.height * scale))
    if threshold is not None:
        gray = ImageOps.expand(gray, border=12, fill=255)
    source = io.BytesIO()
    gray.save(source, format="PNG")
    command = ["tesseract", "stdin", "stdout", "-l", "eng", "--psm", str(psm)]
    if words:
        command.append("tsv")
    proc = subprocess.run(command, input=source.getvalue(), capture_output=True, timeout=10, check=True)
    output = proc.stdout.decode("utf-8")
    if not words:
        return re.sub(r"\s+", " ", output).strip().strip("|[] ")
    return [{"text": row["text"], "x": (int(row["left"]) + int(row["width"]) // 2) // scale,
             "y": (int(row["top"]) + int(row["height"]) // 2) // scale}
            for row in csv.DictReader(io.StringIO(output), delimiter="\t")
            if row.get("text") and row.get("level") == "5"]


def modal_bounds(image):
    """Find the centered light modal, even when the slider list changes height."""
    x, y = image.width // 2, image.height // 2
    pixel = image.load()

    def end(start, direction, check, stop):
        dark = 0
        last = start
        for n in range(start, stop, direction):
            if check(n):
                dark = 0
                last = n
            else:
                dark += 1
                if dark >= 32:
                    break
        return last

    bright = lambda p, q: min(pixel[p, q]) > 175
    left = end(x, -1, lambda p: bright(p, y), -1)
    right = end(x, 1, lambda p: bright(p, y), image.width)
    points = list(range(left + 5, right - 5, 8))
    require(400 <= right - left <= 1150 and points, "No supported centered Manage dialog")
    broad_row = lambda q: sum(bright(p, q) for p in points) >= .70 * len(points)
    top = end(y, -1, broad_row, -1)
    bottom = end(y, 1, broad_row, image.height)
    require(250 <= bottom - top <= 1050, "No supported centered Manage dialog")
    return left, top, right + 1, bottom + 1


def dialog(image, profiles):
    """Read the profile selection, Current badge, names and Apply from actual pixels."""
    left, top, right, bottom = modal_bounds(image)
    width, height = right - left, bottom - top
    panel = image.crop((left, top, right, bottom))
    pixels = panel.load()

    def crop(x0, y0, x1, y1):
        return panel.crop((round(x0), round(y0), round(x1), round(y1)))

    def ink_count(region, threshold=145):
        return sum(region.convert("L").histogram()[:threshold])

    title = ocr(crop(.05 * width, 5, .65 * width, .12 * width), threshold=145)
    require(title == "Workspaces", f"Manage title is not established: {title!r}")
    scan_x = round(.074 * width)
    background = pixels[round(.50 * width), round(.05 * width)][0]
    require(background >= 235, "Expected light Ubuntu dialog")

    def button_pixel(y):
        r, g, b = pixels[scan_x, y]
        return (max(r, g, b) - min(r, g, b) <= 5 and 160 <= r <= background - 6
                or r >= 215 and r - b >= 12 and r - g >= 8)

    positions = merge_runs(
        [y for y in range(round(.15 * width), height - round(.11 * width)) if button_pixel(y)],
        gap=2, minimum=round(.032 * width))
    expected_labels = [*profiles, "Custom workspaces"]
    require(len(positions) == len(expected_labels),
            f"Expected {len(expected_labels)} profile rows, observed {len(positions)}")
    rows = []
    for profile, (start, end) in zip(expected_labels, positions):
        text = ocr(crop(.066 * width, start + 2, .325 * width, end - 1), threshold=143)
        require(text.casefold() == profile.casefold(), f"Profile label expected {profile!r}, read {text!r}")
        rgb = pixels[scan_x, (start + end) // 2]
        marker = crop(.341 * width, start, .435 * width, end + 1)
        current = ocr(marker, threshold=145) if ink_count(marker) > 10 else ""
        require(current in ("", "Current"), f"Unrecognized Current badge: {current!r}")
        rows.append({"id": profile, "label": text, "selected": rgb[0] - rgb[2] >= 12,
                     "current": current == "Current", "point": [left + round(.20 * width), top + (start + end) // 2]})
    selected = [row["id"] for row in rows if row["selected"]]
    current = [row["id"] for row in rows if row["current"]]
    require(len(selected) == 1 and len(current) <= 1, f"Ambiguous Current or selected profile: {rows}")
    # Member names occupy one horizontal line each. Ignore light separators,
    # merge descenders, and reject additional dark text in the named panel.
    x0, x1 = round(.465 * width), round(.93 * width)
    top_limit, bottom_limit = round(.135 * width), height - round(.105 * width)
    text_runs = merge_runs([
        y for y in range(top_limit, bottom_limit)
        if sum(min(pixels[x, y]) < 145 for x in range(x0, x1)) >= 2
    ], gap=3, minimum=4)
    require(bool(text_runs), "Missing profile detail panel")
    labels = []
    details = []
    for start, end in text_runs:
        region = crop(x0, start - 3, x1, end + 4)
        word = ocr(region, threshold=175)
        labels.append(word)
        details.append((word, start, end))
    heading = labels.pop(0)
    if selected[0] == "Custom workspaces":
        require(heading == "Workspace states", f"Missing Custom states: {heading!r}")
        # Sliders have some dark edges, but the three labeled choices must be
        # present in the visible right panel.
        custom_labels = ocr(crop(x0, text_runs[0][1] + 4, x1, bottom_limit), psm=6)
        require(all(label in custom_labels for label in ("Active", "Background", "Parked")),
                "Custom three-state choices did not render")
    else:
        require(heading == "Included workspaces", f"Missing named membership: {heading!r}")
    # The footer's disabled opacity blends text into its gray button. Check
    # actual label luminance separately from OCR so faint Apply is still read.
    footer_y = height - round(.032 * width)
    apply_crop = crop(.69 * width, footer_y - 16, .81 * width, footer_y + 16)
    cancel_crop = crop(.19 * width, footer_y - 16, .31 * width, footer_y + 16)
    gray = apply_crop.convert("L")
    hist = gray.histogram()
    # Both enabled (dark text) and disabled (faint text) are required to have
    # a real label rather than an empty crop.
    lowest = next(i for i, count in enumerate(hist) if count)
    apply_text = ocr(ImageOps.autocontrast(gray), threshold=160)
    cancel_text = ocr(cancel_crop, threshold=160)
    require(apply_text.casefold() == "apply" and cancel_text in ("Cancel", "Close"),
            f"Unexpected action footer: {apply_text!r}, {cancel_text!r}")
    require(lowest <= 170 or 185 <= lowest <= 225, f"Ambiguous Apply contrast {lowest}")
    apply_enabled = lowest <= 170
    return {"bounds": [left, top, right, bottom], "profiles": rows, "selected": selected[0],
            "current": current[0] if current else None, "heading": heading, "members": labels,
            "apply_enabled": apply_enabled, "apply_text_min": lowest,
            "apply_point": [left + round(.75 * width), top + footer_y],
            "cancel_point": [left + round(.25 * width), top + footer_y],
            "custom_details": details if heading == "Workspace states" else []}


def compatible_label(observed, expected, all_names):
    """Tesseract cannot distinguish I and l in the small uppercase label AI.

    Accept that single ambiguous glyph only when exactly one configured name
    could mean it, and preserve the raw OCR string in the evidence.
    """
    if observed == expected:
        return True
    if expected.isupper():
        fold = lambda s: s.replace("I", "l").replace("L", "l")
        return fold(observed) == fold(expected) and sum(fold(name) == fold(expected) for name in all_names) == 1
    return False


def locate_workspace_pill(image, expected, names):
    # On the dark Overview panel, Tesseract sometimes treats the workspace
    # dots as a giant glyph and returns no words at all. Isolate the actual
    # light text by its observed horizontal ink runs, rather than assuming the
    # location of the pill. Alternate thresholds tolerate antialiasing.
    banner = image.crop((0, 0, min(480, image.width), 36))
    words = ocr(banner, psm=11, words=True)
    matches = [(row["x"], row["y"]) for row in words
               if compatible_label(row["text"], expected, names)]
    require(len(matches) <= 1, f"Ambiguous active workspace pill {expected!r}")
    if matches:
        return matches[0]

    band = banner.crop((0, 3, banner.width, 29)).convert("L")
    pixels = band.load()
    matches = []
    for threshold in (110, 145):
        columns = [x for x in range(band.width)
                   if sum(pixels[x, y] >= threshold for y in range(band.height)) >= 2]
        for left, right in merge_runs(columns, gap=8, minimum=3):
            region = band.crop((max(0, left - 3), 0, min(band.width, right + 4), band.height))
            text = ocr(ImageOps.invert(region), psm=7, threshold=255 - threshold)
            if compatible_label(text, expected, names):
                point = ((left + right) // 2, 3 + band.height // 2)
                if not any(abs(old[0] - point[0]) <= 5 for old in matches):
                    matches.append(point)
    require(len(matches) == 1, f"Cannot uniquely locate active workspace pill {expected!r}")
    return matches[0]


class QMP:
    def __init__(self, path, expected_name):
        self.path = path
        self.expected_name = expected_name

    def __enter__(self):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(5)
        try:
            self.socket.connect(str(self.path))
            self.stream = self.socket.makefile("rwb")
            greeting = json.loads(self.stream.readline())
            require("QMP" in greeting, "Invalid QMP greeting")
            self.call("qmp_capabilities")
            require(self.call("query-name")["name"] == self.expected_name, "Unexpected QEMU guest name")
            require(self.call("query-status")["status"] == "running", "Guest is not running")
            require(any(mouse["current"] and mouse["absolute"] for mouse in self.call("query-mice")),
                    "Guest absolute pointer unavailable")
            return self
        except BaseException:
            if hasattr(self, "stream"):
                self.stream.close()
            self.socket.close()
            raise

    def __exit__(self, *_):
        self.stream.close()
        self.socket.close()

    def call(self, command, arguments=None):
        request = {"execute": command}
        if arguments is not None:
            request["arguments"] = arguments
        self.stream.write(json.dumps(request).encode() + b"\r\n")
        self.stream.flush()
        while True:
            line = self.stream.readline()
            require(bool(line), "QMP closed before returning a response")
            reply = json.loads(line)
            require("error" not in reply, f"QMP rejected {command}")
            if "return" in reply:
                return reply["return"]

    def capture(self, path):
        self.call("screendump", {"filename": str(path), "device": "video0", "head": 0})
        magic, dimensions, maximum, raster = path.read_bytes().split(b"\n", 3)
        width, height = map(int, dimensions.split())
        require(magic == b"P6" and maximum == b"255" and width > 1 and height > 1 and len(raster) % height == 0,
                "Unexpected QMP framebuffer")
        stride = len(raster) // height
        require(width * 3 <= stride < width * 3 + 4, "Unexpected framebuffer row stride")
        image = Image.frombytes("RGB", (width, height), raster, "raw", "RGB", stride, 1)
        path.unlink()
        return image

    def click(self, point, image, monitors):
        width, height = image.size
        x, y = point
        require(0 <= x < width and 0 <= y < height, "Click outside verified guest head")
        actual = [(row["x"], row["y"], row["width"], row["height"])
                  for row in sorted(monitors, key=lambda row: row["x"])]
        require(actual == [(i * width, 0, width, height) for i in range(len(actual))] and actual,
                "Unsupported guest monitor topology")
        # vmmouse absolute input spans the complete virtual desktop.
        target = {"device": "video0", "head": 0}
        events = [{"type": "abs", "data": {"axis": axis, "value": value}}
                  for axis, value in (("x", round(x * 32767 / (width * len(actual) - 1))),
                                      ("y", round(y * 32767 / (height - 1))))]
        self.call("input-send-event", {**target, "events": events})
        for down in (True, False):
            self.call("input-send-event", {**target, "events": [
                {"type": "btn", "data": {"down": down, "button": "left"}}]})


def wait_for(observe, timeout, description):
    deadline = time.monotonic() + timeout
    error = None
    while time.monotonic() < deadline:
        try:
            value = observe()
            if value:
                return value
        except ObservationError as exc:
            error = exc
        time.sleep(.2)
    raise ObservationError(f"Timed out: {description}; last observation: {error}")


class Guest:
    """Persistent SSH witness: only redacted observations cross the VM boundary."""
    def __init__(self, args, manifest, output):
        self.args = args
        self.manifest = manifest
        self.output = output

    def __enter__(self):
        here = Path(__file__).resolve().parent
        # Load the shared Matrix under a non-main name; the guest adapter
        # calls it in the same namespace and retains full captures in memory.
        matrix = (here / "lifecycle_matrix_witness.py").read_text()
        adapter = (here / "vm_lifecycle_hud_witness.py").read_text()
        program = ("globals()['__name__'] = 'lifecycle_hud_witness'\n"
                   + f"exec(compile({matrix!r}, 'lifecycle_matrix_witness.py', 'exec'))\n"
                   + adapter)
        options = {key: getattr(self.args, key) for key in (
            "expect_hostname", "expect_user", "expected_release", "command_timeout", "initial_profile")}
        env = ('export PATH="$HOME/.local/bin:/usr/bin:/bin:/snap/bin"; '
               'export XDG_RUNTIME_DIR="/run/user/$(id -u)"; '
               'export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"; '
               'export PYTHONPATH="$(dirname "$(dirname "$(readlink -f "$(command -v wsctl)")")")/src"; ')
        command = env + shlex.join(["python3", "-u", "-c", program,
                                     json.dumps(options), json.dumps(self.manifest)])
        self.error_log = (self.output / "guest-stderr.log").open("xb")
        self.process = subprocess.Popen(["ssh", "-F", str(self.args.ssh_config), "-o", "BatchMode=yes",
                                         "-o", "ConnectTimeout=5", self.args.guest, command],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.error_log)
        self.buffer = b""
        try:
            self.initial = self.response(self.args.command_timeout)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        if self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
        self.process.stdout.close()
        self.error_log.close()

    def response(self, timeout):
        import select
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if b"\n" not in self.buffer:
                remaining = max(0, deadline - time.monotonic())
                if not select.select([self.process.stdout], [], [], remaining)[0]:
                    break
                chunk = os.read(self.process.stdout.fileno(), 65536)
                require(bool(chunk), "Guest witness stopped before reporting")
                self.buffer += chunk
                continue
            line, self.buffer = self.buffer.split(b"\n", 1)
            row = json.loads(line)
            with (self.output / "guest-events.jsonl").open("a") as stream:
                stream.write(json.dumps(row) + "\n")
            if "failure" in row:
                raise ObservationError("Guest witness: " + row["failure"])
            if "reply" in row:
                return row["reply"]
        raise ObservationError("Guest witness response timed out")

    def call(self, action, *, timeout=None, **params):
        require(self.process.poll() is None, "Guest witness unavailable")
        self.process.stdin.write(json.dumps({"action": action, **params}).encode() + b"\n")
        self.process.stdin.flush()
        return self.response(timeout or self.args.command_timeout)


class Suite:
    def __init__(self, guest, qmp, args, manifest, output):
        self.guest = guest
        self.qmp = qmp
        self.args = args
        self.manifest = manifest
        self.output = output
        self.cases = []
        self.frame = 0
        self.profiles = list(manifest["profiles"])
        self.names = [row["name"] for row in manifest["workspaces"].values()]
        self.initial = guest.initial["profile"]

    def screenshot(self, label):
        self.frame += 1
        path = self.output / f"{self.frame:03d}-{label}.png"
        image = self.qmp.capture(path.with_suffix(".ppm"))
        image.save(path)
        return image

    def click(self, point, image):
        status = self.guest.call("status", timeout=25)
        self.qmp.click(point, image, status["monitors"])

    def read(self, label):
        image = self.screenshot(label)
        return image, dialog(image, self.profiles)

    def expected(self, image, view, *, selected, current, enabled):
        require((view["selected"], view["current"], view["apply_enabled"]) ==
                (selected, current, enabled),
                f"Manage mismatch: expected selected={selected}, current={current}, Apply={enabled}; "
                f"observed {view['selected']}, {view['current']}, {view['apply_enabled']}")
        if selected != "Custom workspaces":
            expected = [row["name"] for key, row in self.manifest["workspaces"].items()
                        if self.manifest["profiles"][selected][key] != "parked"]
            require(len(view["members"]) == len(expected) and all(
                compatible_label(value, name, self.names) for value, name in zip(view["members"], expected)),
                f"{selected}: expected membership {expected}, OCR observed {view['members']}")
        return image, view

    def observed(self, label, *, selected, current, enabled=False):
        def inspect():
            return self.expected(*self.read(label), selected=selected, current=current, enabled=enabled)
        image, view = wait_for(inspect, 18, label)
        self.record(label, view)
        return image, view

    def record(self, name, evidence):
        item = {"case": name, "evidence": evidence}
        self.cases.append(item)
        with (self.output / "cases.jsonl").open("a") as stream:
            stream.write(json.dumps(item) + "\n")
        print(json.dumps({"pass": name}), flush=True)

    def open(self, selected, *, from_overview=False):
        if from_overview:
            self.guest.call("overview", visible=True)
            wait_for(lambda: self.guest.call("status", timeout=25)["overview"], 10, "Overview opened")
        state = self.guest.call("status", timeout=25)
        # Detect the actual workspace label on a fresh frame. Overview can
        # briefly animate the panel; never click an assumed unlabeled location.
        def panel():
            shot = self.screenshot("desktop")
            return shot, locate_workspace_pill(shot, state["active"], self.names)

        image, point = wait_for(panel, 12, "active workspace pill")
        self.click(point, image)

        def menu():
            shot = self.screenshot("menu")
            area = shot.crop((0, 33, min(540, shot.width), min(560, shot.height)))
            candidates = [row for row in ocr(area, psm=11, words=True)
                          if row["text"].casefold().strip(".…") == "manage"]
            if len(candidates) != 1:
                return None
            row = candidates[0]
            return shot, (row["x"], row["y"] + 33)

        shot, point = wait_for(menu, 12, "Manage menu entry")
        self.click(point, shot)
        result = self.observed("reopen-current", selected=selected or "Custom workspaces", current=selected)
        require(not self.guest.call("status", timeout=25)["overview"], "Manage did not dismiss Overview")
        return result

    def choose(self, shot, view, name, *, current, enabled):
        choices = [row for row in view["profiles"] if row["id"] == name]
        require(len(choices) == 1, "Ambiguous target profile")
        self.click(choices[0]["point"], shot)
        return self.observed("preview-" + ("custom" if name == "Custom workspaces" else name),
                             selected=name, current=current, enabled=enabled)

    def cancel(self, shot, view):
        self.click(view["cancel_point"], shot)

    def assert_unchanged(self, before, label):
        after = self.guest.call("status", timeout=25)
        require(all(after[key] == before[key] for key in ("profile", "token", "rows")) and not after["busy"],
                f"Unexpected mutation while {label}")
        self.record(label, {"profile": after["profile"], "token_unchanged": True})

    def custom_change(self, shot, view, *, current):
        key = self.manifest["direct_workspace"]
        name = self.manifest["workspaces"][key]["name"]
        state = self.guest.call("status", timeout=25)
        target = "background" if state["rows"][key]["desired"] != "background" else "parked"
        left, top, right, bottom = view["bounds"]
        width = right - left
        details = view["custom_details"]
        positions = [i for i, row in enumerate(details) if compatible_label(row[0], name, self.names)]
        require(len(positions) == 1, f"Custom workspace {name!r} is not visible")
        index = positions[0]
        label_row = next((row for row in details[index + 1:index + 4]
                          if all(word in row[0] for word in ("Active", "Background", "Parked"))), None)
        require(label_row is not None, "Three slider choices unavailable for target")
        choice = shot.crop((left + round(.465 * width), top + label_row[1] - 4,
                            left + round(.93 * width), top + label_row[2] + 5))
        words = [row for row in ocr(choice, psm=7, words=True) if row["text"].casefold() == target]
        require(len(words) == 1, f"Custom slider target {target} not found")
        self.click((left + round(.465 * width) + words[0]["x"],
                    top + label_row[1] - 4 + words[0]["y"]), shot)
        shot, view = self.observed("custom-slider-draft", selected="Custom workspaces", current=current, enabled=True)
        return shot, view, target

    def apply(self, shot, view, *, profile=None, workspace=None, target=None):
        before = self.guest.call("before", profile=profile, workspace=workspace, target=target)
        self.click(view["apply_point"], shot)

        def completed():
            state = self.guest.call("status", timeout=25)
            if state["busy"] or any((row["desired"], row["observed"], row["phase"]) !=
                                    (before["desired"][key], before["desired"][key], "idle")
                                    for key, row in state["rows"].items()):
                return None
            if profile is not None and (state["token"] == before["token"] or state["profile"] != profile):
                return None
            return state

        state = wait_for(completed, self.args.command_timeout, "confirmed profile transition")
        verified = self.guest.call("after")
        self.record("actual-apply", {"profile": state["profile"], "target": profile or target, "native": verified})
        # The successfully verified operation must close Manage. Reopening must
        # redisplay the confirmed named profile, or Custom after direct change.
        wait_for(lambda: not self.is_open(), 20, "Manage closes after verified Apply")
        return state["profile"]

    def is_open(self):
        # Only a genuine matching modal title means Manage is open. Capture
        # failures and QMP transport errors propagate instead of passing.
        image = self.screenshot("dialog-presence")
        try:
            left, top, right, _ = modal_bounds(image)
        except ObservationError:
            return False
        width = right - left
        title = ocr(image.crop((left + round(.05 * width), top + 5,
                                left + round(.65 * width), top + round(.12 * width))), threshold=145)
        return title == "Workspaces"

    def run(self):
        current = self.initial
        baseline = self.guest.call("status", timeout=25)
        if self.is_open():
            shot, view = self.observed("initial-current", selected=current, current=current)
        else:
            shot, view = self.open(current, from_overview=True)
        # Every preset preview must display its exact members without executing
        # any lifecycle operation. The current badge stays on the confirmed one.
        for profile in self.profiles:
            shot, view = self.choose(shot, view, profile, current=current, enabled=profile != current)
            self.assert_unchanged(baseline, "preview-no-mutation-" + profile)
        self.cancel(shot, view)
        wait_for(lambda: not self.is_open(), 12, "Cancel closes Manage")
        self.assert_unchanged(baseline, "cancel-profile-preview")
        shot, view = self.open(current)
        shot, view = self.choose(shot, view, "Custom workspaces", current=current, enabled=False)
        shot, view, _ = self.custom_change(shot, view, current=current)
        self.cancel(shot, view)
        wait_for(lambda: not self.is_open(), 12, "Custom Cancel closes Manage")
        self.assert_unchanged(baseline, "cancel-custom-slider")
        shot, view = self.open(current)
        # Test each named profile through real Apply and reopen. This supplements
        # the independent CLI test of every ordered profile pair.
        path = self.args.profile_path or [p for p in self.profiles if p != current] + [current]
        final = self.args.final_profile or self.initial
        if path[-1] != final:
            path.append(final)
        for profile in path:
            if profile == current:
                self.expected(shot, view, selected=current, current=current, enabled=False)
                continue
            shot, view = self.choose(shot, view, profile, current=current, enabled=True)
            current = self.apply(shot, view, profile=profile)
            shot, view = self.open(current)
        if self.args.custom_apply:
            shot, view = self.choose(shot, view, "Custom workspaces", current=current, enabled=False)
            shot, view, target = self.custom_change(shot, view, current=current)
            current = self.apply(shot, view, workspace=self.manifest["direct_workspace"], target=target)
            require(current is None, "Custom change still matches a named profile")
            shot, view = self.open(current)
            shot, view = self.choose(shot, view, final, current=current, enabled=True)
            current = self.apply(shot, view, profile=final)
            shot, view = self.open(current)
        self.cancel(shot, view)
        wait_for(lambda: not self.is_open(), 12, "Final Cancel closes Manage")
        # A CLI change while the dialog is closed must be reflected when opened.
        if self.args.external_change:
            other = next(profile for profile in self.profiles if profile != current)
            self.guest.call("before", profile=other)
            self.guest.call("external")
            result = self.guest.call("after")
            shot, view = self.open(other)
            self.record("external-cli-profile-on-reopen", result)
            shot, view = self.choose(shot, view, final, current=other, enabled=True)
            current = self.apply(shot, view, profile=final)
            shot, view = self.open(current)
            self.cancel(shot, view)
            wait_for(lambda: not self.is_open(), 12, "Final Cancel closes Manage")
        finish = self.guest.call("finish", profile=final)
        return {"status": "pass", "initial": self.initial, "final": final,
                "cases": self.cases, **finish}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="Opt in to mutation of the verified disposable VM")
    parser.add_argument("--ssh-config", type=Path, required=True)
    parser.add_argument("--guest", required=True)
    parser.add_argument("--expect-hostname", required=True)
    parser.add_argument("--expect-user", required=True)
    parser.add_argument("--expected-inventory", type=Path, required=True)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--qmp-socket", type=Path, required=True)
    parser.add_argument("--qmp-name", required=True)
    parser.add_argument("--initial-profile")
    parser.add_argument("--final-profile")
    parser.add_argument("--profile-path", nargs="+")
    parser.add_argument("--command-timeout", type=int, default=180)
    parser.add_argument("--custom-apply", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--external-change", action=argparse.BooleanOptionalAction, default=True)
    args = parser.parse_args()
    if not args.run:
        parser.error("--run is required for disposable VM GUI mutation")
    os.umask(0o077)
    manifest = json.loads(args.expected_inventory.read_text())
    profiles = manifest["profiles"]
    require(manifest["version"] == 1 and len(profiles) >= 2, "invalid fixture inventory")
    for profile in [args.initial_profile, args.final_profile, *(args.profile_path or [])]:
        require(profile is None or profile in profiles, "unknown configured profile")
    require(re.fullmatch(r"r-[a-f0-9]{24}", args.expected_release) is not None,
            "expected immutable revision is required")
    require(args.command_timeout >= 20 and not args.guest.startswith("-"), "invalid guest options")
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        with QMP(args.qmp_socket, args.qmp_name) as qmp, Guest(args, manifest, args.output) as guest:
            result = Suite(guest, qmp, args, manifest, args.output).run()
    except Exception as exc:
        result = {"status": "fail", "reason": str(exc) if isinstance(exc, ObservationError) else type(exc).__name__}
    with (args.output / "result.json").open("x") as stream:
        json.dump(result, stream, indent=2)
    print(json.dumps({key: value for key, value in result.items() if key != "cases"}), flush=True)
    return 0 if result["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
