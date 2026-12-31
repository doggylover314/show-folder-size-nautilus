#!/usr/bin/env python3
"""Are watches created only for the folders that stay watched, and is a
changed row re-measured as soon as its rate limit allows?

Two things that used to cost time you could see:

  1. Every folder shown got its GFileMonitor at once.  Opening a folder with
     2,000 subfolders created thousands on the GTK main thread and cancelled
     all but the last MONITOR_LIMIT.  Now _watch only takes a place in the
     LRU order, and _create_watches fills the places still held a moment
     later.  What ends up watched, and in what order, must be the same.
  2. A change waited REFRESH_MIN_MS even after minutes of quiet.  The same
     limit now counts from the row's last measurement.

Runs the real methods on a stand-in for `self`, with a clock and timers the
test controls.  Run directly, or via tests/run-tests.sh.  Exits non-zero on
failure.
"""
import os
import random
import sys
import tempfile
import time
from collections import OrderedDict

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

from gi.repository import Gio, GLib  # noqa: E402

Col = m.ShowFolderSizeColumn


class Clock:
    """time.monotonic and GLib's timers, moved on by hand."""

    def __init__(self):
        self.now = 1000.0
        self.timers = {}                  # id -> [due, interval, callback]
        self.added = 0

    def monotonic(self):
        return self.now

    def timeout_add(self, ms, callback, *args):
        self.added += 1
        self.timers[self.added] = [self.now + ms / 1000.0, ms / 1000.0,
                                   lambda: callback(*args)]
        return self.added

    def source_remove(self, timer):
        del self.timers[timer]

    def run(self, seconds):
        end = self.now + seconds
        while self.timers:
            timer = min(self.timers, key=lambda t: self.timers[t][0])
            due, interval, callback = self.timers[timer]
            if due > end:
                break
            self.now = max(self.now, due)
            if callback():
                self.timers[timer][0] = self.now + interval
            else:
                self.timers.pop(timer, None)
        self.now = end


class FakeTime:
    """The time module as the extension sees it, on the test's clock."""

    def __init__(self, clock):
        self.monotonic = clock.monotonic
        self.time_ns = time.time_ns


class FakeGLib:
    SOURCE_REMOVE = GLib.SOURCE_REMOVE
    SOURCE_CONTINUE = GLib.SOURCE_CONTINUE
    Error = GLib.Error

    def __init__(self, clock):
        self.timeout_add = clock.timeout_add
        self.source_remove = clock.source_remove


class Monitor:
    created = 0

    def __init__(self, path):
        Monitor.created += 1
        self.path = path
        self.cancelled = 0

    def cancel(self):
        self.cancelled += 1


class Column:
    """The state the watch and refresh code uses, with its real methods."""

    _listed, _list_in_view = True, lambda self: True
    # And there is no tracker: see test_tracker_column.py for when there is.
    _live, _left_pending = {}, ()
    _ask_tracker = lambda self, path: False         # noqa: E731
    _forget_tracked, _is_remote = _ask_tracker, _ask_tracker

    def __init__(self, clock, refuse=()):
        self.clock = clock
        self.refuse = set(refuse)         # folders GIO will not watch
        self.monitor_cost = 0.0           # seconds one monitor takes
        self.changes = []
        self.measured = []                # (path, when it was queued)
        self.made = []
        self._monitors, self._deep = OrderedDict(), OrderedDict()
        self._watch_id, self._watch_since = None, 0
        self._watch_free = m.WATCHES_AT_ONCE
        self._rows, self._cost = OrderedDict(), {}
        self._jobs, self._queued_at = {}, {}
        self._verified = OrderedDict()
        self._scanned, self._scans_pending = set(), 0
        self._refresh_due, self._refresh_id = set(), None
        self._refresh_at = 0.0

    def _new_monitor(self, path):
        self.clock.now += self.monitor_cost
        if path in self.refuse:
            return None
        self.made.append(Monitor(path))
        return self.made[-1]

    def _on_fs_change(self, _monitor, changed, _other, event):
        self.changes.append((changed.get_path(), event))

    def _enqueue(self, path, _mtime_ns, _file_info):
        self._jobs[path] = ["info"]
        self._queued_at[path] = self.clock.now
        self.measured.append((path, round(self.clock.now, 3)))

    def finish(self, path, cost=0.0):
        """What _on_result records."""
        self._jobs.pop(path), self._queued_at.pop(path)
        self._cost[path] = cost
        self._verified[path] = self.clock.now


for name in ("_watch", "_watch_deep", "_fill_place",
             "_create_watches", "_create_watch", "_on_scanned",
             "_refresh_wait", "_schedule_refresh", "_refresh_rows"):
    setattr(Column, name, getattr(Col, name))


class Eager:
    """_watch and _watch_deep as they were: every monitor created at once."""

    def __init__(self):
        self._monitors, self._deep = OrderedDict(), OrderedDict()

    def _watch(self, path):
        if path in self._monitors:
            self._monitors.move_to_end(path)
            return
        self._monitors[path] = self._deep.pop(path, None) or Monitor(path)
        while len(self._monitors) > m.MONITOR_LIMIT:
            self._monitors.popitem(last=False)[1].cancel()

    def _watch_deep(self, path):
        if path in self._monitors:
            return
        if path in self._deep:
            self._deep.move_to_end(path)
            return
        self._deep[path] = Monitor(path)
        while len(self._deep) > m.DEEP_WATCH_LIMIT:
            self._deep.popitem(last=False)[1].cancel()


real_time, real_glib, real_stat = m.time, m.GLib, os.stat


def use(clock):
    m.time, m.GLib = FakeTime(clock), FakeGLib(clock)


class OldFolder:
    st_mtime_ns = 0


# --- 1. the same folders watched, for less ----------------------------------
print("_watch / _watch_deep -- the same watches as before, created late:")


def replay(calls, pause_every=0, run=True):
    """Run `calls` through the old code and the new.  Returns both."""
    clock = Clock()
    use(clock)
    os.stat = lambda _path: OldFolder     # none of these folders exist
    old, new = Eager(), Column(clock)
    try:
        for index, (kind, path) in enumerate(calls):
            getattr(old, kind)(path)
            getattr(new, kind)(path)
            if pause_every and index % pause_every == 0:
                clock.run(0.06)           # a batch in the middle of it
        if run:
            clock.run(5)
    finally:
        os.stat = real_stat
    return old, new, clock


# Opening a folder of 2,000: each row touches the folder being viewed, then
# itself, and later its own subfolder.
opening = []
for i in range(2000):
    opening += [("_watch", "/view"), ("_watch", "/view/%d" % i)]
    opening += [("_watch_deep", "/view/%d/sub" % i)]
Monitor.created = 0
old, new, clock = replay(opening)
total = Monitor.created - len(new.made)
check("2,000 rows: same folders watched, in the same order",
      (list(new._monitors), list(new._deep)),
      (list(old._monitors), list(old._deep)))
check("... including the folder being viewed", "/view" in new._monitors, True)
check("... with few monitors beyond one per watched folder (%d, was %d)"
      % (len(new.made), total),
      (len(new.made) <= m.MONITOR_LIMIT + m.DEEP_WATCH_LIMIT
       + m.WATCHES_AT_ONCE, total), (True, 4001))

old, new, clock = replay([(kind, path) for i in range(22) for kind, path in
                          (("_watch", "/home"), ("_watch", "/home/%d" % i))],
                         run=False)
check("an ordinary folder: every row is watched without a delay",
      (list(new._monitors), None in new._monitors.values(), clock.now),
      (list(old._monitors), False, Clock().now))
clock.run(1)
check("... and then as many may be again",
      (new._watch_free, new._watch_id, clock.timers),
      (m.WATCHES_AT_ONCE, None, {}))

rng = random.Random(7)
for label, pause in (("in one go", 0), ("with batches in between", 1000)):
    # Overlapping names, so that rows get promoted from below, evicted,
    # touched again and re-created.
    mixed = [(rng.choice(["_watch", "_watch", "_watch_deep"]),
              "/m/%d" % rng.randrange(1500)) for _ in range(6000)]
    Monitor.created = 0
    old, new, clock = replay(mixed, pause)
    total = Monitor.created - len(new.made)
    check("a random mix %s: same watches, same order" % label,
          (list(new._monitors), list(new._deep)),
          (list(old._monitors), list(old._deep)))
    live = list(new._monitors.values()) + list(new._deep.values())
    check("... every one real, for its own folder, and not cancelled",
          [x for p, x in zip(list(new._monitors) + list(new._deep), live)
           if x is None or x.path != p or x.cancelled], [])
    check("... every other one cancelled exactly once",
          {x.cancelled for x in new.made if x not in live} <= {1}, True)
    check("... no folder in both sets",
          set(new._monitors) & set(new._deep), set())
    check("... with fewer monitors (%d, was %d)" % (len(new.made), total),
          len(new.made) < total, True)
    check("... and the timer stops", (new._watch_id, clock.timers),
          (None, {}))


# --- 2. creating them -------------------------------------------------------
# What waits, so nothing may be created right away from here on.
m.WATCHES_AT_ONCE = 0
print("\n_create_watches -- filling the places:")
with tempfile.TemporaryDirectory() as root:
    def folders(count, start=0):
        made = [os.path.join(root, "%03d" % i)
                for i in range(start, start + count)]
        for path in made:
            os.makedirs(path, exist_ok=True)
            os.utime(path, (1, 1))        # long before any watch
        return made

    clock = Clock()
    use(clock)
    col = Column(clock)
    paths = folders(20)
    for path in paths:
        col._watch(path)
    check("asking creates nothing yet, and sets one timer",
          (len(col.made), clock.added), (0, 1))
    col.monitor_cost = m.WATCH_BUDGET_S / 3.5
    clock.run(m.WATCH_DELAY_MS / 1000.0 + 0.001)
    check("one batch stops when its time is up, newest first",
          [x.path for x in col.made], paths[:-5:-1])
    clock.run(1)
    check("... and later ones do the rest",
          (len(col.made), None in col._monitors.values(), col._watch_id),
          (20, False, None))
    col.monitor_cost = m.WATCH_BUDGET_S * 10
    col._watch(folders(1, 50)[0])
    col._watch(folders(1, 51)[0])
    clock.run(1)
    check("a monitor slower than the whole budget still gets created",
          len(col.made), 22)

    clock = Clock()
    use(clock)
    col = Column(clock)
    row, below, gone = folders(3)
    col._watch_deep(below)
    clock.run(1)
    monitor = col._deep[below]
    col._watch(below)
    check("a real watch from below is promoted at once, not re-created",
          (col._monitors[below] is monitor, below in col._deep,
           monitor.cancelled, clock.timers), (True, False, 0, {}))

    col._watch_deep(row)
    col._watch(row)
    check("a waiting one is promoted too, and is in one place only",
          (row in col._monitors, row in col._deep), (True, False))
    col._watch(gone)
    col._watch_deep(gone)
    os.rmdir(gone)
    clock.run(1)
    check("a folder deleted while it waits is dropped, not watched",
          (gone in col._monitors, len(col.made)), (False, 2))
    folders(3)
    col._watch(gone)
    clock.run(1)
    check("... and is watched when it is back and shown again",
          col._monitors[gone].path, gone)

    col = Column(clock, refuse=[row])
    col._watch(row)
    clock.run(1)
    check("a folder that cannot be watched gives up its place",
          (row in col._monitors, col._watch_id), (False, None))
    col.refuse.clear()
    col._watch(row)
    clock.run(1)
    check("... and the next _watch tries again", col._monitors[row].path, row)

    # The time between asking and creating must not hide a change.
    col = Column(clock)
    col._watch(row)
    col._watch(below)
    open(os.path.join(below, "new"), "w").close()
    os.utime(gone, (4e9, 4e9))
    col._watch(gone)
    clock.run(1)
    check("a file added while its folder waits is still noticed",
          col.changes, [(below, Gio.FileMonitorEvent.CHANGED)])

    col = Column(clock)
    col._rows[root] = "info"
    col._scans_pending = 1
    col._watch_deep(row)
    col._on_scanned(root, None)
    check("a tree that outgrew the limit drops its waiting watches",
          (dict(col._deep), col._scans_pending), ({}, 0))
    clock.run(1)
    check("... and none is created for it", col.made, [])

    # The one real thing here: GIO itself, and the real _new_monitor.
    m.time, m.GLib = real_time, real_glib
    col = Column(clock)
    col._new_monitor = lambda path: Col._new_monitor(col, path)
    col._watch(row)
    loop = GLib.MainLoop()
    GLib.timeout_add(200, lambda: open(os.path.join(row, "x"), "w").close())
    GLib.timeout_add(600, loop.quit)
    loop.run()
    check("with real GIO: created by the timer, and reporting",
          (isinstance(col._monitors[row], Gio.FileMonitor),
           os.path.join(row, "x") in [p for p, _event in col.changes]),
          (True, True))
    col._monitors[row].cancel()
    check("an error that is not a GLib.Error is no monitor, not a crash",
          Col._new_monitor(col, None), None)


# --- 3. when a changed row is measured --------------------------------------
print("\n_schedule_refresh / _refresh_rows -- the first change does not wait:")
GROUP = m.REFRESH_GROUP_MS / 1000.0
MIN = m.REFRESH_MIN_MS / 1000.0


def near(times, want):
    """Within 5ms: timers are whole milliseconds, rounded up."""
    return (len(times) == len(want)
            and all(abs(a - b) <= 0.005 for a, b in zip(times, want)))


with tempfile.TemporaryDirectory() as root:
    small, big = os.path.join(root, "small"), os.path.join(root, "big")
    os.mkdir(small)
    os.mkdir(big)

    def view(small_age, big_age=1e6, big_cost=0.0):
        """Two rows, last measured that many seconds ago."""
        clock = Clock()
        use(clock)
        col = Column(clock)
        col._rows.update({small: "s", big: "b"})
        col._cost[big] = big_cost
        col._verified.update({small: clock.now - small_age,
                              big: clock.now - big_age})
        return clock, col

    def times(col, path):
        return [when - 1000.0 for p, when in col.measured if p == path]

    clock, col = view(small_age=60)
    for _ in range(9):
        col._schedule_refresh([small, root])
        clock.run(0.01)
    clock.run(1)
    check("quiet until now: measured after the grouping delay",
          near(times(col, small), [GROUP]), True)
    check("... once for the whole burst, with one timer", clock.added, 1)

    clock, col = view(small_age=0.4)
    col._schedule_refresh([small])
    clock.run(5)
    check("measured 0.4s ago: waits for the rest of REFRESH_MIN_MS",
          near(times(col, small), [MIN - 0.4]), True)

    clock, col = view(small_age=60)
    del col._verified[small]
    col._schedule_refresh([small])
    clock.run(5)
    check("never measured this session: also just the grouping delay",
          near(times(col, small), [GROUP]), True)

    def download(path, cost, seconds):
        """A change every 50ms.  Returns when each measurement started."""
        clock, col = view(small_age=60, big_cost=cost)
        for _ in range(int(seconds / 0.05)):
            if path in col._jobs and clock.now - col._queued_at[path] >= cost:
                col.finish(path, cost)
            col._schedule_refresh([path])
            clock.run(0.05)
        return times(col, path)

    starts = download(small, 0.0, 20)
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    check("a long download, small folder: every 1s, never sooner",
          (len(starts) >= 18, [g for g in gaps if not MIN <= g <= MIN + 0.06]),
          (True, []))
    starts = download(big, 2.0, 60)
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    check("a long download, 2s to measure: every 8s, never sooner",
          (len(starts), [g for g in gaps if not 8.0 <= g <= 8.06]), (8, []))

    clock, col = view(small_age=60)
    col._enqueue(small, 0, "s")           # and its result never comes
    col._schedule_refresh([small])
    clock.run(10.5)
    check("a row still being measured is looked at once per interval",
          (len(col.measured), clock.added), (1, 11))
    col.finish(small)
    clock.run(5)
    check("... and measured again after its result, for the change",
          len(col.measured), 2)

    # Two rows, one timer: neither gets the other's limit.
    clock, col = view(small_age=60, big_age=2.0, big_cost=2.0)
    col._schedule_refresh([small])
    clock.run(0.05)
    col._schedule_refresh([big])          # joins the timer already set
    check("one timer at a time", len(clock.timers), 1)
    clock.run(20)
    check("a big folder that joins a small one's timer keeps its limit",
          (near(times(col, small), [GROUP]), near(times(col, big), [4.0])),
          (True, True))

    clock, col = view(small_age=60, big_age=2.0, big_cost=2.0)
    col._schedule_refresh([big])
    clock.run(0.5)
    col._schedule_refresh([small])
    check("a sooner row replaces the timer", len(clock.timers), 1)
    clock.run(20)
    check("... so a small folder does not wait for a big one",
          (near(times(col, small), [0.5 + GROUP]),
           near(times(col, big), [4.0])), (True, True))

m.time, m.GLib = real_time, real_glib

print("\n%d failure(s)" % len(fails))
for line in fails:
    print("  " + line)
sys.exit(1 if fails else 0)
