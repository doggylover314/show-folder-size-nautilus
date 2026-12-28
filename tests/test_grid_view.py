#!/usr/bin/env python3
"""Does everything stop in grid view, and does every size come back?

The column exists only in list view, but Nautilus asks for its values in grid
view just the same, and does not ask again when a window switches.  So, with
the real class, real folders, real watches and a real main loop:

  1. When is "no list in view" believed?  Only if grid view was chosen last
     AND nobody but Python and Nautilus' list of columns holds our column,
     and never when any part of that cannot be told.
  2. In grid view: no measuring, no listing, no watches, and no FileInfo kept
     alive.  What is already known is shown.
  3. Switching to a list: every folder shown meanwhile gets its size, also
     when there are more of them than are ever watched.
  4. The last list going away stops what is outstanding, whether a setting
     says so or not.  Measurements already running still arrive, and must not
     pass for the answer to a question asked later.
  5. All of that while switching back and forth quickly.

Only Nautilus is made up: its settings, its files, and its list views, which
are here what they are to the extension -- something holding a reference to
the column.  How the real one behaves was tried in Nautilus 46.4.

Run directly, or via tests/run-tests.sh.  Exits non-zero on failure.
"""
import gc
import os
import sys
import tempfile
import threading
import time
from collections import OrderedDict

os.environ["SHOW_FOLDER_SIZE_CACHE"] = ""       # nothing is written to disk
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

fails = []


def check(label, got, want):
    ok = got == want
    print("  %-62s %s" % (label, "PASS" if ok else "FAIL"))
    if not ok:
        fails.append("%s: wanted %r, got %r" % (label, want, got))


try:
    from nautilus_stub import load_extension
    m = load_extension()
except Exception as exc:
    print("SKIP: cannot import the extension here: %r" % (exc,))
    sys.exit(0)

from gi.repository import Gio, GLib, GObject  # noqa: E402

LIST, GRID = "list-view", m.GRID_VIEW


# --- a Nautilus -----------------------------------------------------------------

class Column(GObject.GObject):
    name = GObject.Property(type=str)
    attribute = GObject.Property(type=str)
    label = GObject.Property(type=str)
    description = GObject.Property(type=str)
    xalign = GObject.Property(type=float)


class Settings:
    """Both schemas in one: the keys have different names."""

    def __init__(self):
        self.values = {m.FOLDER_VIEWER_KEY: LIST, m.CAPTIONS_KEY: ["none"] * 3}
        self.handlers, self.read = {}, set()
        self.fail = False

    def connect(self, signal, handler):
        self.handlers[signal.partition("::")[2]] = handler

    def get(self, key):
        if self.fail:
            raise RuntimeError("no reading")
        if key in self.handlers:
            self.read.add(key)
        return self.values[key]

    get_string = get_strv = get

    def set(self, key, value):
        if self.values[key] != value:           # as GSettings: no change,
            self.values[key] = value            # no signal; and none either
            if key in self.read:                # for a key never read since
                self.handlers[key](self, key)   # somebody connected


class FakeGio:
    """Gio, with this test's settings in place of the user's."""

    def __init__(self, settings, missing=()):
        self.opened = []
        schemas = {m.NAUTILUS_PREFERENCES_SCHEMA: m.FOLDER_VIEWER_KEY,
                   m.NAUTILUS_GRID_SCHEMA: m.CAPTIONS_KEY}

        class Schema:
            def __init__(self, key):
                self.has_key = lambda k: k == key and k not in missing

        class Source:
            def lookup(self, name, _recursive):
                return (Schema(schemas[name]) if name not in missing else None)

        class SettingsSchemaSource:
            get_default = staticmethod(
                lambda: None if "source" in missing else Source())

        class SettingsClass:
            new = staticmethod(
                lambda name: self.opened.append(name) or settings)

        self.SettingsSchemaSource = SettingsSchemaSource
        self.Settings = SettingsClass

    def __getattr__(self, name):
        return getattr(Gio, name)


class Place:
    def __init__(self, path):
        self.get_path = lambda: path


class File(GObject.GObject):
    """A FileInfo: a real GObject, so that weak references to it are real."""

    provider = None

    def __init__(self, path):
        super().__init__()
        self.path, self.text, self.asked = path, None, 0

    def get_uri_scheme(self):
        return "file"

    def get_location(self):
        return Place(self.path)

    def add_string_attribute(self, _name, value):
        self.text = value

    def get_string_attribute(self, _name):
        return self.text

    def invalidate_extension_info(self):
        self.ask()                              # Nautilus may do so at once

    def ask(self):
        self.asked += 1
        File.provider.update_file_info(self)

    def says(self):
        return m.visible_text(self.text or "")


real_gio, real_abi = m.Gio, m.NAUTILUS_ABI
m.Nautilus.Column = Column
m._ensure_column_visible = lambda: None
saved = OrderedDict()                           # what the cache file holds
m.load_cache = lambda: OrderedDict(saved)
m.WATCHDOG_INTERVAL_S = 1                       # or its end takes 5s to see


class Nautilus:
    """One running file manager with our extension in it."""

    def __init__(self, viewer=LIST, abi="4.0", missing=(), fail=False):
        self.settings = Settings()
        self.settings.values[m.FOLDER_VIEWER_KEY] = viewer
        self.settings.fail = fail
        m.NAUTILUS_ABI, m.Gio = abi, FakeGio(self.settings, missing)
        self.gio = m.Gio
        self.col = File.provider = m.ShowFolderSizeColumn()
        self.columns = None
        self.views = []

    def list_view(self):
        if self.columns is None:                # made for the first list view
            self.columns = Gio.ListStore.new(Column)
            self.columns.append(self.col.get_columns()[0])
        view = Gio.ListStore.new(Column)
        view.append(self.columns.get_item(0))
        self.views.append(view)
        return view

    def choose(self, viewer, window=None):
        """Ctrl+1 or Ctrl+2 in a window: `window` is its list view, if any."""
        self.settings.set(m.FOLDER_VIEWER_KEY, viewer)
        if viewer == LIST:
            return self.list_view()
        self.views.remove(window)
        window.remove_all()
        return None

    def outstanding(self):
        """Everything that must be gone when nobody is looking."""
        c = self.col
        return {name: value for name, value in (
            ("jobs", len(c._jobs)), ("queued at", len(c._queued_at)),
            ("requeues", len(c._requeues)), ("rows", len(c._rows)),
            ("queue", c._work_queue.qsize()), ("scans", c._scans_pending),
            ("monitors", len(c._monitors)), ("deep", len(c._deep)),
            ("due", len(c._refresh_due)), ("scanned", len(c._scanned)),
            ("rereads", len(c._awaiting_reread)),
            ("verified", len(c._verified)), ("cost", len(c._cost)),
            ("refresh timer", c._refresh_id), ("watch timer", c._watch_id),
        ) if value}

    def timers(self):
        c = self.col
        return [t for t in (c._pump_id, c._pump_fast_id, c._watchdog_id,
                            c._view_id, c._ask_id) if t is not None]


def run(until, seconds=20):
    """The main loop, until something is true.  False if it never was."""
    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while not until():
        if time.monotonic() > deadline:
            return False
        if not context.iteration(False):
            time.sleep(0.001)
    return True


def settle(seconds=0.3):
    run(lambda: False, seconds)


def fill(path, size):
    with open(path, "wb") as handle:
        handle.truncate(size)


# --- 1. deciding ----------------------------------------------------------------
print("_list_in_view -- only with both reasons is it no:")
n = Nautilus(LIST)
check("list view chosen last: yes, with no list view to be seen",
      n.col._list_in_view(), True)
view = n.list_view()
check("Nautilus gets the same column every time",
      n.col.get_columns()[0] is n.col.get_columns()[0], True)
check("... which is ours, complete",
      [n.col._column.get_property(p) for p in ("name", "attribute", "xalign")],
      [m.COLUMN_ID, m.ATTRIBUTE, 1.0])
n.settings.set(m.FOLDER_VIEWER_KEY, GRID)
check("grid chosen last, but a window still has a list: yes",
      n.col._list_in_view(), True)
second = n.list_view()
view.remove_all()
check("... whichever of two windows it is", n.col._list_in_view(), True)
second.remove_all()
check("... and once that one is gone: no", n.col._list_in_view(), False)
n.settings.set(m.CAPTIONS_KEY, ["size", m.ATTRIBUTE, "none"])
check("our sizes are written under the icons: yes",
      n.col._list_in_view(), True)

n = Nautilus(GRID)
check("only ever grid view, columns not even asked for: no",
      n.col._list_in_view(), False)
n.settings.fail = True
n.settings.set(m.FOLDER_VIEWER_KEY, "something-new")
check("the setting cannot be read any more: yes", n.col._list_in_view(), True)

for label, options in (
        ("ABI 3.0", {"abi": "3.0"}),
        ("no schema source", {"missing": ["source"]}),
        ("no preferences schema", {"missing": [m.NAUTILUS_PREFERENCES_SCHEMA]}),
        ("no viewer key", {"missing": [m.FOLDER_VIEWER_KEY]}),
        ("no captions key", {"missing": [m.CAPTIONS_KEY]}),
        ("settings that cannot be read", {"fail": True})):
    n = Nautilus(GRID, **options)
    check("%s: always yes" % label, n.col._list_in_view(), True)
    if "missing" in options:
        check("... without opening settings that are not there",
              n.gio.opened, [])
n = Nautilus(GRID, abi="3.0")
check("ABI 3.0 also gets a new column each time, as ever",
      n.col.get_columns()[0] is n.col.get_columns()[0], False)
check("a viewer nobody has heard of counts as a list",
      Nautilus("tree-view").col._list_in_view(), True)


with tempfile.TemporaryDirectory() as root:
    # More than are watched, held as rows, or measured at once.
    COUNT = m.MONITOR_LIMIT + 60
    folders = [os.path.join(root, "%04d" % i) for i in range(COUNT)]
    for index, path in enumerate(folders):
        os.makedirs(os.path.join(path, "sub"))
        fill(os.path.join(path, "sub", "file"), 1_000_000 + index * 1000)

    def sizes(start=1_000_000):
        return [m.format_size(start + i * 1000) for i in range(COUNT)]

    # --- 2. grid view -----------------------------------------------------------
    print("\nin grid view -- nothing happens:")
    known = folders[0]
    saved[known] = (os.lstat(known).st_mtime_ns, 7_000_000)
    n = Nautilus(GRID)
    run(lambda: n.col._cache_loaded)
    saved.clear()
    measured = []
    real_size = m.directory_size
    m.directory_size = lambda path: measured.append(path) or real_size(path)
    files = [File(path) for path in folders]
    for file in files:
        file.ask()
    settle()
    check("no work, no watches, no rows", n.outstanding(), {})
    check("nothing measured, and no thread was started for it",
          (measured, n.col._workers), ([], []))
    check("no timer is left running", n.timers(), [])
    check("a size already known is there, the rest says Calculating...",
          ([f.says() for f in files[:2]], {f.says() for f in files[2:]}),
          ([m.format_size(7_000_000), m.PENDING_TEXT], {m.PENDING_TEXT}))
    check("every folder is noted", len(n.col._unseen), COUNT)
    plain = File(os.path.join(known, "sub", "file"))
    plain.ask()
    check("... and only folders", len(n.col._unseen), COUNT)
    left = files.pop().weak_ref()
    del file                                    # the loop's, and the same one
    gc.collect()
    check("noting one does not keep it alive", left(), None)

    # --- 3. to a list -----------------------------------------------------------
    print("\nto list view -- every size comes, unasked:")
    window = n.choose(LIST)
    files.append(File(folders[-1]))
    files[-1].ask()                             # a new one, in between
    check("%d folders, %d of them watched: all have their size"
          % (COUNT, m.MONITOR_LIMIT),
          (run(lambda: [f.says() for f in files] == sizes()),
           len(n.col._monitors)), (True, m.MONITOR_LIMIT))
    check("... also the one whose saved size was wrong",
          files[0].says(), m.format_size(1_000_000))
    check("nothing is left to ask about", len(n.col._unseen), 0)
    settle()

    # --- 4. and back --------------------------------------------------------------
    print("\nto grid view -- everything stops:")
    last = folders[-2]                          # asked about last: a row
    watches = (list(n.col._monitors.values()) + list(n.col._deep.values()))
    check("(before: watches on rows and below them)",
          (len(n.col._monitors) > 0, len(n.col._deep) > 0), (True, True))
    window = n.choose(GRID, window)
    run(lambda: not n.col._listed)
    check("all of it is gone", n.outstanding(), {})
    check("... and every watch is cancelled",
          {w.is_cancelled() for w in watches}, {True})
    watches.clear()
    # That row was measured a moment ago, and nothing sees this:
    fill(os.path.join(last, "sub", "file"), 5_000_000)
    before = len(measured)
    settle(m.REFRESH_MIN_MS / 1000.0 + 0.3)
    check("a change on disk moves nothing",
          (n.outstanding(), measured[before:], files[-2].says()),
          ({}, [], sizes()[-2]))
    check("pump and watchdog stop by themselves",
          run(lambda: not n.timers(), 5), True)
    window = n.choose(LIST)
    check("back in a list: the new size, although just measured before",
          run(lambda: files[-2].says() == m.format_size(5_000_000)), True)
    watched = run(lambda: n.col._deep.get(os.path.join(last, "sub")))
    fill(os.path.join(last, "sub", "file"), 6_000_000)
    check("... and it is watched again",
          (watched, run(lambda: files[-2].says() == m.format_size(6_000_000))),
          (True, True))
    fill(os.path.join(last, "sub", "file"), 1_000_000 + (COUNT - 2) * 1000)
    run(lambda: [f.says() for f in files] == sizes())
    settle()

    # With measurements that do not end before the test says so.
    gate = threading.Event()
    running = []

    def slow(path):
        number = real_size(path)                # what it was when it began
        running.append(path)
        gate.wait()
        return number

    print("\nwith work outstanding:")
    m.directory_size = slow
    n = Nautilus(LIST)
    window = n.list_view()
    n.col._watch_free = 0                       # so that watches wait
    files = [File(path) for path in folders]
    for file in files:
        file.ask()
    run(lambda: len(running) == m.WORKER_COUNT)
    col = n.col
    col._scan_tree(folders[-1])
    col._refresh_due.add(folders[-1])
    col._schedule_refresh([folders[-2]])
    check("(before: jobs, a scan, a refresh, watches not created yet)",
          (len(col._jobs), col._scans_pending, col._refresh_id is not None,
           None in col._monitors.values()), (COUNT, 1, True, True))
    began = set(running)
    timers = [col._refresh_id, col._watch_id]
    n.choose(GRID, window)
    n.col._list_in_view()                       # before either is due
    check("all of it is gone, scan included", n.outstanding(), {})
    find = GLib.MainContext.default().find_source_by_id
    check("... and both timers really are", [find(t) for t in timers],
          [None, None])
    check("... and may be created at once again",
          col._watch_free, m.WATCHES_AT_ONCE)
    check("all folders are noted, those waiting for a result too",
          len(col._unseen), COUNT)
    m.directory_size = real_size
    gate.set()
    check("the ones that were running arrive: kept as known sizes",
          run(lambda: set(col._cache) == began), True)
    check("... and nothing more: no watch, no check, no cell",
          (n.outstanding(), {f.says() for f in files}),
          ({}, {m.PENDING_TEXT}))
    check("... and pump and watchdog stop", run(lambda: not n.timers(), 5),
          True)
    n.choose(LIST)
    check("the list gets all sizes",
          run(lambda: [f.says() for f in files] == sizes()), True)
    settle()

    # A measurement from before, answering after everything was asked again.
    print("\nan old answer is not taken for a new one:")
    for label, old_first in (("it comes before the new one", True),
                             ("it comes after the new one", False)):
        path = tempfile.mkdtemp(dir=root)
        fill(os.path.join(path, "file"), 1_000_000)
        gates = [threading.Event(), threading.Event()]
        begun = []

        def staged(folder):
            number = real_size(folder)
            mine = gates[len(begun)]
            begun.append(folder)
            mine.wait()
            return number

        m.directory_size = staged
        n = Nautilus(LIST)
        window = n.list_view()
        file = File(path)
        file.ask()
        run(lambda: len(begun) == 1)
        n.choose(GRID, window)
        run(lambda: not n.col._listed)
        fill(os.path.join(path, "file"), 2_000_000)
        n.choose(LIST)
        run(lambda: len(begun) == 2)
        order = [0, 1] if old_first else [1, 0]
        gates[order[0]].set()
        settle(0.15)
        middle = file.says()
        gates[order[1]].set()
        settle(0.15)
        check("%s: only the new one is shown" % label, (middle, file.says()),
              (m.PENDING_TEXT if old_first else m.format_size(2_000_000),
               m.format_size(2_000_000)))
        check("... and kept", n.col._cache[path][1], 2_000_000)
    m.directory_size = real_size

    # The last list goes, and no setting changes: grid view was chosen last
    # before that, in the other window.
    print("\nthe last list goes without a word -- noticed at the next work:")

    def two_windows(count=3, ready=True):
        n = Nautilus(LIST)
        first, second = n.list_view(), n.list_view()
        files = [File(path) for path in folders[:count]]
        n.choose(GRID, second)
        for file in files:
            file.ask()
        if ready:
            run(lambda: [f.says() for f in files] == sizes()[:count])
            settle(0.15)
        return n, first, files

    n, first, files = two_windows()
    changed = os.path.join(folders[1], "sub", "file")
    fill(changed, 3_000_000)
    check("one list, one grid, grid chosen last: a change still shows",
          run(lambda: files[1].says() == m.format_size(3_000_000)), True)
    n.choose(GRID, first)
    settle(0.15)
    check("(nothing has told us yet)", n.col._listed, True)
    kept = n.col._cache[folders[1]]
    fill(changed, 4_000_000)
    check("a change on disk: noticed, and everything stops",
          (run(lambda: not n.col._listed), n.outstanding()), (True, {}))
    check("... without marking or measuring anything",
          (n.col._cache[folders[1]] is kept, files[1].says()),
          (True, m.format_size(3_000_000)))
    n.choose(LIST)
    check("... and the size is right once there is a list",
          run(lambda: files[1].says() == m.format_size(4_000_000)), True)
    fill(changed, 1_001_000)

    n, first, files = two_windows()
    n.choose(GRID, first)
    files[0].ask()
    check("a file being asked about", (n.col._listed, n.outstanding()),
          (False, {}))

    n, first, files = two_windows()
    n.col._schedule_refresh([folders[0]])
    n.choose(GRID, first)
    n.col._refresh_rows()
    check("a changed row that was waiting its turn",
          (n.col._listed, n.outstanding()), (False, {}))

    n, first, files = two_windows()
    n.choose(GRID, first)
    n.col._on_result(folders[0], 0, 123, 0.0, n.col._epoch)
    check("a result: kept, and nothing else",
          (n.col._listed, n.outstanding(), n.col._cache[folders[0]]),
          (False, {}, (0, 123)))

    n, first, files = two_windows()
    n.col._watch_free = 0
    n.col._watch(root + "/0003")
    n.choose(GRID, first)
    check("watches waiting to be created",
          (n.col._create_watches(), n.col._listed, n.outstanding()),
          (GLib.SOURCE_REMOVE, False, {}))

    # --- 5. back and forth --------------------------------------------------------
    print("\nquick switching:")
    n = Nautilus(GRID)
    run(lambda: n.col._cache_loaded)
    files = [File(path) for path in folders]
    for file in files:
        file.ask()
    window, stops = None, 0
    for turn in range(24):
        was = n.col._epoch
        window = (n.choose(LIST) if window is None
                  else n.choose(GRID, window))
        # From within the wait to well past it.
        run(lambda: False, (0.0, 0.03, 0.11, 0.16)[turn % 4])
        stops += n.col._epoch - was
        if turn % 5 == 0:
            files[turn].ask()                   # notices before the timer
    check("(24 switches, some too quick to stop anything)",
          0 < stops <= 12, True)
    if window is None:
        window = n.choose(LIST)
    check("ending in a list: every size is there",
          run(lambda: [f.says() for f in files] == sizes()), True)
    settle()
    check("... no job, scan or folder to ask about is left over",
          (len(n.col._jobs), n.col._scans_pending, len(n.col._unseen),
           n.col._work_queue.qsize()), (0, 0, 0, 0))
    n.choose(GRID, window)
    run(lambda: not n.col._listed)
    check("ending in grid view: nothing outstanding",
          (n.outstanding(), run(lambda: not n.timers(), 5)), ({}, True))

    # Interrupted halfway through asking.
    asked = [f.asked for f in files]
    for file in files:
        file.ask()
    noted = len(n.col._unseen)
    real_budget, m.DRAIN_BUDGET_S = m.DRAIN_BUDGET_S, 0.0005
    window = n.choose(LIST)
    run(lambda: 0 < len(n.col._unseen) < noted)
    n.choose(GRID, window)
    n.col._list_in_view()
    check("stopped while asking: no folder is forgotten",
          (0 < noted, len(n.col._unseen)), (True, noted))
    m.DRAIN_BUDGET_S = real_budget
    n.choose(LIST)
    check("... and the next list has every size",
          run(lambda: not n.col._unseen and not n.col._jobs
              and [f.says() for f in files] == sizes()), True)

    # Browsing in grid view for a long time.
    n = Nautilus(GRID)
    files, most = [], 0
    for index in range(5 * m.UNSEEN_PRUNE_AT):
        file = File(folders[index % COUNT])
        file.path += "/" * (1 + index // COUNT)     # a new name each time
        file.ask()
        files = (files + [file])[-10:]
        most = max(most, len(n.col._unseen))
    check("folders long gone are not kept noted",
          most <= m.UNSEEN_PRUNE_AT, True)
    check("... those still there are",
          {f.path for f in files} <= set(n.col._unseen), True)

m.Gio, m.NAUTILUS_ABI = real_gio, real_abi

print("\n%d failure(s)" % len(fails))
for line in fails:
    print("  " + line)
sys.exit(1 if fails else 0)
