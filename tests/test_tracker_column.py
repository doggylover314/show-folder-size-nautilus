#!/usr/bin/env python3
"""The column with the tracker behind it: the real one, and a real main loop.

What is shown has to be right with it, without it, and whenever that changes in
between.  The tracker is compiled for this; without a C compiler there is
nothing to test with.
"""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from nautilus_stub import REPO, load_extension      # noqa: E402

fails, passes = [], 0


def check(label, got, want):
    global passes
    ok = got == want
    passes += ok
    if not ok:
        fails.append(label)
    print("  %-62s %s" % (label, "PASS" if ok else "FAIL\n    got  %.300r\n"
                          "    want %.300r" % (got, want)), flush=True)


compiler = shutil.which(os.environ.get("CC", "gcc")) or shutil.which("cc")
if not compiler:
    print("SKIP: there is no C compiler")
    raise SystemExit(0)

box = os.path.realpath(tempfile.mkdtemp(prefix="tracker-column-"))
program, where = box + "/tracker", box + "/socket"
subprocess.run([compiler, "-O1", "-o", program,
                REPO + "/tracker/tracker.c"], check=True)
os.environ["SHOW_FOLDER_SIZE_TRACKER"] = where
os.environ["SHOW_FOLDER_SIZE_CACHE"] = box + "/cache"
try:
    m = load_extension()
except Exception as exc:
    print("SKIP: cannot import the extension here: %r" % (exc,))
    raise SystemExit(0)
from gi.repository import Gio, GLib, GObject      # noqa: E402

m._ensure_column_visible = lambda: None
m.TRACKER_RETRY_S = 0.2
m.WATCHDOG_INTERVAL_S = 1


class Place:
    def __init__(self, path):
        self.get_path = lambda: path


class File(GObject.GObject):
    """A FileInfo.  A real GObject, as who else holds on to it matters."""

    def __init__(self, path):
        super().__init__()
        self.path, self.text, self.written = path, None, 0

    def get_uri_scheme(self):
        return "file"

    def get_location(self):
        return Place(self.path)

    def add_string_attribute(self, _name, value):
        self.text = value
        self.written += 1

    def get_string_attribute(self, _name):
        return self.text

    def invalidate_extension_info(self):
        column.update_file_info(self)


class Tracker:
    def __init__(self, *options, wait=True):
        self.process = subprocess.Popen(
            [program, home, "--socket", where, *options],
            stderr=subprocess.DEVNULL)
        while not os.path.exists(where):
            time.sleep(0.005)
        if wait:
            time.sleep(0.3)

    def stop(self, how=signal.SIGTERM):
        self.process.send_signal(how)
        self.process.wait()
        if os.path.exists(where):
            os.unlink(where)


def run(until, seconds=8):
    """The main loop, until something is true.  How long it took, or None."""
    context = GLib.MainContext.default()
    began = time.monotonic()
    while not until():
        if time.monotonic() - began > seconds:
            return None
        if not context.iteration(False):
            time.sleep(0.0005)
    return time.monotonic() - began


def settle(seconds=0.3):
    end = time.monotonic() + seconds
    run(lambda: time.monotonic() > end, seconds + 1)


def write(path, size, mode="wb"):
    with open(path, mode) as out:
        out.write(b"x" * size)


def show(folder):
    """Open a folder: its folders become rows, and the view holds them."""
    view = Gio.ListStore.new(File)
    for name in sorted(os.listdir(folder)):
        if os.path.isdir(folder + "/" + name):
            view.append(File(folder + "/" + name))
    for number in range(view.get_n_items()):
        column.update_file_info(view.get_item(number))
    return view


def rows(view):
    return [view.get_item(i) for i in range(view.get_n_items())]


def right(view):
    return all(row.text == m.cell_value(*(lambda size: (size[0], None, size[1])
                                          )(m.directory_size(row.path)))
               for row in rows(view))


def tracked(view):
    return sum(row.path in column._live for row in rows(view))


def fresh():
    global column
    # The one before may still be winding down, so count for each its own.
    column = new = m.ShowFolderSizeColumn()
    real, new.measured = new._enqueue, []

    def enqueue(path, *rest):
        new.measured.append(path)
        real(path, *rest)

    new._enqueue = enqueue
    run(lambda: column._cache_loaded)


home = box + "/home"
for name in ("big", "small", "empty", "other"):
    os.makedirs(home + "/" + name)
for number in range(60):                # more than DEEP_SCAN_LIMIT
    os.makedirs("%s/big/%d/deep/er" % (home, number))
    write("%s/big/%d/deep/er/f" % (home, number), number)
write(home + "/small/f", 5000)
write(home + "/other/f", 70)
os.symlink(home, box + "/link")

try:
    print("without a tracker")
    fresh()
    view = show(home)
    check("measured as always", run(lambda: right(view)) is not None, True)
    check("...by measuring", (sorted(column.measured), tracked(view)),
          (sorted(row.path for row in rows(view)), 0))

    print("one is started later")
    tracker = Tracker()
    view = show(home)
    check("a folder that is opened then uses it",
          run(lambda: tracked(view) == 4 and right(view)) is not None, True)
    column.measured.clear()

    print("with a tracker")
    fresh()
    view = show(home)
    took = run(lambda: right(view))
    check("all rows are right", took is not None, True)
    print("    ...after %.1f ms" % ((took or 0) * 1000))
    check("nothing was measured, no row is watched",
          (column.measured, [row.path for row in rows(view)
                             if row.path in column._monitors], column._deep),
          ([], [], {}))
    settle()
    before = {row.path: row.written for row in rows(view)}
    write(home + "/big/7/deep/er/new", 123456)
    took = run(lambda: right(view))
    check("a change four levels down in a big folder shows",
          took is not None, True)
    print("    ...after %.1f ms" % ((took or 0) * 1000))
    settle(0.5)
    written = {row.path[len(home) + 1:]: row.written - before[row.path]
               for row in rows(view)}
    check("...is written to its own row only", {
        name for name, times in written.items() if times}, {"big"})
    # Twice if the tracker looked while the file was only half there.
    check("...and no more often than need be", written["big"] <= 2, True)
    shutil.rmtree(home + "/big/8")
    os.rename(home + "/small/f", home + "/empty/f")
    check("deleting and moving shows",
          run(lambda: right(view)) is not None, True)
    growing = time.monotonic() + 1.5
    before = rows(view)[3].written
    while time.monotonic() < growing:
        write(home + "/small/growing", 1000, "ab")
        settle(0.01)
    check("a growing file: updated as it grows, a few times a second",
          3 <= rows(view)[3].written - before <= 9, True)
    check("...and right in the end", run(lambda: right(view)) is not None, True)
    check("and still nothing was measured", column.measured, [])

    print("rows")
    by_link = show(box + "/link")
    check("a folder reached through a link",
          run(lambda: right(by_link) and tracked(by_link) == 4) is not None,
          True)
    write(home + "/other/f", 71)
    check("...changes in both windows", run(
        lambda: right(by_link) and right(view)) is not None, True)
    del by_link
    write(home + "/other/f", 72)
    run(lambda: right(view))
    settle(0.6)
    check("a closed window is noticed at the next change",
          home + "/other" in column._live, True)
    check("...", box + "/link/other" in column._live, False)
    os.mkdir(home + "/made")
    write(home + "/made/f", 10)
    row = File(home + "/made")
    view.append(row)
    column.update_file_info(row)
    check("a new folder", run(lambda: right(view)) is not None, True)
    check("...without measuring", column.measured, [])

    print("trouble")
    tracker.stop(signal.SIGKILL)
    write(home + "/small/f", 99)
    check("it is killed: measured as before",
          run(lambda: right(view) and not column._live) is not None, True)
    check("...each row once", len(set(column.measured)) >= 5, True)
    settle()
    write(home + "/small/f", 98765)
    check("...and changes are noticed the old way",
          run(lambda: right(view)) is not None, True)
    tracker = Tracker()
    column.measured.clear()
    settle()
    for row in rows(view):
        column.update_file_info(row)
    check("it is back: used again",
          run(lambda: tracked(view) == 5 and right(view)) is not None, True)
    fresh()
    tracker.process.send_signal(signal.SIGSTOP)
    view = show(home)
    took = run(lambda: right(view))
    check("it hangs: measured after a second",
          took is not None and 0.8 < took < 3, True)
    write(home + "/small/f", 4)
    check("...and changes are noticed",
          run(lambda: right(view)) is not None, True)
    tracker.process.send_signal(signal.SIGCONT)
    check("...until it answers", run(lambda: tracked(view) == 5) is not None,
          True)
    write(home + "/small/f", 5)
    check("...", run(lambda: right(view)) is not None, True)
    tracker.stop()

    print("folders that it does not follow")
    tracker = Tracker("--max-watches", "3")
    fresh()
    view = show(home)
    check("not enough watches: the rest is measured",
          run(lambda: right(view)) is not None, True)
    check("...", 0 < len(column.measured) and tracked(view) < 5, True)
    write(home + "/big/9/deep/er/new", 5)
    settle(0.2)
    tracker.stop()
    tracker = Tracker("--without", home + "/big/3")
    fresh()
    view = show(home)
    check("something is left out: measured, and added",
          run(lambda: right(view)) is not None, True)
    check("...without measuring the rest",
          (column.measured, list(column._left)), ([], [home + "/big/3"]))
    write(home + "/big/3/deep/er/new", 1111)
    m.REMOTE_CHECK_S = 1
    column._remote_tick()
    settle(1.1)
    column._remote_tick()
    check("...and measured again now and then",
          run(lambda: right(view)) is not None, True)
    tracker.stop()

    tracker = Tracker("--without", home + "/big")
    fresh()
    view = show(home)
    check("a row that is left out itself: the old way, with its watches",
          run(lambda: right(view)) is not None
          and home + "/big" in column._monitors, True)
    tracker.stop()

    print("folders on other computers")
    fresh()
    view = show(home)
    run(lambda: right(view))
    settle(0.5)
    write(home + "/big/3/deep/er/new", 2222)    # too deep to be noticed
    settle(0.5)
    check("(this change is not noticed by itself)", right(view), False)
    column._remote_mounts = ((home + "/",), time.monotonic() + 1000)
    settle(1)
    column._remote_tick()
    check("...but on a network folder it is, a little later",
          run(lambda: right(view)) is not None, True)
    for label, places in (("...and nothing goes on if none is shown",
                           ("/nowhere/",)),
                          ("...or if its window was closed", (home + "/",))):
        column._remote_mounts = (places, time.monotonic() + 1000)
        if places[0] != "/nowhere/":
            view.remove_all()
        column._remote_tick()
        settle(0.5)                         # what was due before that
        column.measured.clear()
        settle(1.5)
        check(label, (column._remote_tick(), column.measured), (False, []))

    print("grid view, and ejecting")
    tracker = Tracker()
    fresh()
    view = show(home)
    run(lambda: tracked(view) == 5)
    column._list_in_view = lambda: False
    column._listed = False
    column._stop_everything()
    check("only grid views: the connection is closed",
          (column._tracker._socket, column._live, column._names,
           column._asked_id), (None, {}, {}, None))
    write(home + "/small/f", 1)
    settle(0.5)
    check("...and nothing arrives", right(view), False)
    column._listed = True
    del column._list_in_view
    column._ask_about_unseen()
    check("a list again: all is there again",
          run(lambda: tracked(view) == 5 and right(view)) is not None, True)
    asked = []
    column._tracker.ask = lambda *words: asked.append(words)

    class Mount:
        def get_root(self):
            return Place("/media/stick")

    column._on_ejecting(None, Mount())
    check("a drive about to be ejected is let go", asked,
          [("release", "/media/stick")])
finally:
    try:
        tracker.stop(signal.SIGKILL)
    except (NameError, OSError):
        pass
    shutil.rmtree(box, ignore_errors=True)

print("\n%d passed, %d failed%s" % (passes, len(fails), "".join(
    "\n  " + label for label in fails)))
sys.exit(bool(fails))
