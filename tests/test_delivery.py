#!/usr/bin/env python3
"""Does a finished measurement reach its cell, quickly and only once?

What is checked, all without a file manager:

  1. _on_result writes the cell and reads it back.  Only a cell that did not
     take the value, or a folder that changed while it was being measured,
     sends Nautilus round again with _nudge.  Doing that for every folder
     doubled the work.
  2. _hand_over and _drain: everything the workers finish arrives, once, also
     when four threads push at the same time, when one item fails, and when
     there is more than fits in one go.
  3. The worker does not read the tree of a row that is gone, and does not
     build trace lines nobody will see.
  4. _pump_fast runs while results keep coming and gets out of the way when
     they do not, and _pump is still there underneath.

That add_string_attribute() alone redraws a real cell was read in the
Nautilus source (see _write_cell) and seen in a real Nautilus 46.4; it cannot
be shown here.

Run directly, or via tests/run-tests.sh.  Exits non-zero on failure.
"""
import os
import sys
import tempfile
import threading
import time
from collections import OrderedDict, deque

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

from gi.repository import GLib  # noqa: E402

Col = m.ShowFolderSizeColumn


class Stand:
    """A bare object to stand in for the provider's `self`."""

    _listed, _list_in_view = True, lambda self: True
    # And there is no tracker: see test_tracker_column.py for when there is.
    _live, _left_pending = {}, ()
    _ask_tracker = lambda self, path: False         # noqa: E731
    _forget_tracked, _is_remote = _ask_tracker, _ask_tracker

    def __init__(self, **state):
        self.__dict__.update(state)


def bind(stand, *names):
    """Give a stand-in the real methods it calls on itself."""
    for name in names:
        method = getattr(Col, name)
        setattr(stand, name,
                lambda *a, _m=method, **k: _m(stand, *a, **k))


class Cell:
    """A FileInfo that counts what is done to it."""

    def __init__(self, text=None, takes=True, reads=True, writes=True):
        self.text, self.takes = text, takes
        self.reads, self.writes = reads, writes
        self.changed = self.invalidated = 0

    def get_string_attribute(self, name):
        if not self.reads:
            raise RuntimeError("no reading")
        return self.text if name == m.ATTRIBUTE else None

    def add_string_attribute(self, name, value):
        if not self.writes:
            raise RuntimeError("no writing")
        self.changed += 1
        if self.takes and name == m.ATTRIBUTE:
            self.text = value

    def invalidate_extension_info(self):
        self.invalidated += 1


# --- 1. a result reaches its cell ---------------------------------------------
print("_on_result -- write, read back, and ask again only if needed:")
SIZE = 5_000_000
WANT = m.cell_value(SIZE)

with tempfile.TemporaryDirectory() as folder:
    mtime = os.lstat(folder).st_mtime_ns
    timers = []

    def deliver(cells, path=folder, mtime_ns=mtime, num_bytes=SIZE):
        st = Stand(_rows=OrderedDict(), _cost={}, _verified=OrderedDict(),
                   _cache=OrderedDict(), _dirty_shards=set(), _queued_at={},
                   _requeues={}, _awaiting_reread=set(), watched=[],
                   _jobs={path: list(cells)} if cells else {},
                   _schedule_save=lambda: None)
        st._watch = st.watched.append
        st._cell_text = Col._cell_text
        bind(st, "_write_cell", "_nudge")
        timers.clear()
        real = m.GLib.timeout_add
        m.GLib.timeout_add = lambda ms, fn, *a, **k: timers.append(ms) or 1
        try:
            Col._on_result(st, path, mtime_ns, num_bytes)
        finally:
            m.GLib.timeout_add = real
        return st

    cell = Cell(m.cell_value(0, m.PENDING_TEXT))
    st = deliver([cell])
    check("the size is in the cell", cell.text, WANT)
    check("... written once", cell.changed, 1)
    check("... without asking Nautilus to come back for it",
          (cell.invalidated, st._awaiting_reread, timers), (0, set(), []))
    check("the folder being viewed is kept among the watched ones",
          st.watched, [folder, os.path.dirname(folder)])

    cell = Cell(WANT)
    st = deliver([cell])
    check("a cell that already says so is not touched at all",
          (cell.changed, cell.invalidated, timers), (0, 0, []))

    good, bad = Cell(), Cell(takes=False)
    st = deliver([good, bad])
    check("a cell that did not take the value: Nautilus is asked again",
          (bad.invalidated, st._awaiting_reread, timers),
          (1, {folder}, [m.REFRESH_INTERVAL_MS]))
    check("... for that cell only", (good.text, good.invalidated), (WANT, 0))

    cell = Cell(reads=False)
    deliver([cell])
    check("a cell that cannot be read back: written, and asked again",
          (cell.text, cell.changed, cell.invalidated), (WANT, 1, 1))

    good, bad = Cell(), Cell(writes=False)
    deliver([bad, good])
    check("a cell that cannot be written does not stop the next one",
          (bad.invalidated, good.text), (1, WANT))

    cell = Cell()
    deliver([cell], mtime_ns=mtime - 1)
    check("changed while being measured: shown, and asked again",
          (cell.text, cell.invalidated), (WANT, 1))

    cell = Cell()
    deliver([cell], path=folder + "/gone")
    check("deleted while being measured: asked again", cell.invalidated, 1)

    cell = Cell("old")
    deliver([cell], num_bytes=-1)
    check("a failed measurement blanks the cell",
          (cell.text, cell.invalidated), ("", 0))

    st = deliver([])
    check("a second answer for the same job touches no cell",
          (st._cache[folder], st._awaiting_reread, timers),
          ((mtime, SIZE), set(), []))


# --- 2. from the workers to the main thread -----------------------------------
print("\n_hand_over / _drain -- everything arrives, once:")


def inbox_stand(**state):
    st = Stand(_inbox=deque(), _drain_due=False, _pump_start=lambda: None,
               **state)
    bind(st, "_hand_over", "_drain")
    return st


scheduled = []
real_idle_add = m.GLib.idle_add
m.GLib.idle_add = lambda fn, *a, **k: scheduled.append(k.get("priority")) or 1
try:
    st = inbox_stand()
    got = []
    for i in range(5):
        st._hand_over(got.append, i)
    check("five results in a row: one callback, at PRIORITY_DEFAULT",
          scheduled, [GLib.PRIORITY_DEFAULT])
    check("... which handles them in order and is done",
          (st._drain(), got), (GLib.SOURCE_REMOVE, [0, 1, 2, 3, 4]))
    st._hand_over(got.append, 5)
    check("the next result schedules a new one", len(scheduled), 2)

    # Something that arrives while the last item is being handled finds the
    # flag still set and schedules nothing, so _drain has to look again.
    st = inbox_stand()
    got = []
    scheduled.clear()
    st._hand_over(lambda: st._hand_over(got.append, "late"))
    check("a result that arrives during _drain is not left behind",
          (st._drain(), got, st._drain_due, len(scheduled)),
          (GLib.SOURCE_REMOVE, ["late"], False, 1))

    st = inbox_stand()
    got = []
    reported = []
    real_hook = sys.excepthook
    sys.excepthook = lambda kind, value, trace: reported.append(kind)
    try:
        st._hand_over(got.append, "before")
        st._hand_over(lambda: 1 / 0)
        st._hand_over(got.append, "after")
        result = st._drain()
    finally:
        sys.excepthook = real_hook
    check("one that fails is reported and takes nothing else with it",
          (result, got, reported),
          (GLib.SOURCE_REMOVE, ["before", "after"], [ZeroDivisionError]))

    st = inbox_stand()
    got = []
    for i in range(4):
        st._hand_over(lambda i=i: (got.append(i),
                                   time.sleep(m.DRAIN_BUDGET_S * 0.7)))
    first = st._drain()
    in_first = len(got)
    check("more than fits in one go: stops, and asks to be called again",
          (first, 0 < in_first < 4, st._drain_due),
          (GLib.SOURCE_CONTINUE, True, True))
    rounds = 0
    while st._drain() == GLib.SOURCE_CONTINUE and rounds < 10:
        rounds += 1
    check("... and gets through the rest", got, [0, 1, 2, 3])

    def refuse(*_args, **_kwargs):
        raise RuntimeError("no main loop today")

    st = inbox_stand()
    got = []
    m.GLib.idle_add = refuse
    try:
        st._hand_over(got.append, "kept")
        raised = False
    except RuntimeError:
        raised = True
    m.GLib.idle_add = lambda fn, *a, **k: scheduled.append(1) or 1
    st._hand_over(got.append, "next")
    st._drain()
    check("if idle_add fails, the result comes with the next one",
          (raised, got), (True, ["kept", "next"]))
finally:
    m.GLib.idle_add = real_idle_add

# The same with real threads and a real main loop.
st = inbox_stand()
loop = GLib.MainLoop()
got = []
THREADS, EACH = 4, 5000


def arrive(who, number):
    got.append((who, number))
    if len(got) == THREADS * EACH:
        # Not at once: anything delivered twice should have time to show up.
        GLib.timeout_add(50, loop.quit)


def push(who):
    for number in range(EACH):
        st._hand_over(arrive, who, number)
        if number % 97 == 0:
            time.sleep(0.0001)          # let the inbox run empty now and then


threads = [threading.Thread(target=push, args=(who,), daemon=True)
           for who in range(THREADS)]
GLib.timeout_add_seconds(20, loop.quit)       # if something went missing
for thread in threads:
    thread.start()
loop.run()
check("four threads, 20000 results: none lost, none twice",
      (len(got), len(set(got))), (THREADS * EACH, THREADS * EACH))
check("... each thread's in the order it finished them",
      all([n for who, n in got if who == t] == list(range(EACH))
          for t in range(THREADS)), True)
check("... and nothing is left scheduled", (len(st._inbox), st._drain_due),
      (0, False))


# --- 3. the worker --------------------------------------------------------------
print("\n_worker_loop -- no work that nobody is waiting for:")


class Jobs:
    """A work queue that ends the worker once it is empty."""

    def __init__(self, *jobs):
        self.jobs = list(jobs)

    def get(self):
        if not self.jobs:
            raise SystemExit
        return self.jobs.pop(0)


def work(*jobs, **state):
    st = Stand(_work_queue=Jobs(*jobs), _rows=OrderedDict(), sent=[],
               _on_scanned="scanned", _on_result="result")
    st.__dict__.update(state)
    st._hand_over = lambda callback, *args: st.sent.append((callback,) + args)
    try:
        Col._worker_loop(st)
    except SystemExit:
        pass
    return st.sent


with tempfile.TemporaryDirectory() as folder:
    os.mkdir(os.path.join(folder, "sub"))
    with open(os.path.join(folder, "sub", "file"), "w") as handle:
        handle.write("x" * 1234)

    listed, formatted, logged = [], [], []
    real = m._small_tree, m.format_size, m._log, m._DEBUG
    m._small_tree = lambda p, n: listed.append(p) or real[0](p, n)
    m.format_size = lambda n: formatted.append(n) or real[1](n)
    m._log = logged.append
    try:
        check("a row that is still there is scanned",
              work(("scan", folder), _rows=OrderedDict({folder: 1})),
              [("scanned", folder, [os.path.join(folder, "sub")])])
        listed.clear()
        check("a row that is gone is reported back all the same",
              work(("scan", folder)), [("scanned", folder, [])])
        check("... but its tree is not read", listed, [])

        m._DEBUG = False
        sent = work(("measure", folder, 7, 3))
        check("a measurement is handed over with its mtime, size and cost",
              (sent[0][:4], len(sent), 0 <= sent[0][4] < 5),
              (("result", folder, 7, 1234), 1, True))
        check("... and with the epoch it was asked for in, and no mark",
              sent[0][5:], (3, False))
        check("tracing off: no trace lines, no formatting",
              (logged, formatted), ([], []))
        m._DEBUG = True
        work(("measure", folder, 7, 3))
        check("tracing on: both lines, with the size",
              (len(logged), formatted), (2, [1234]))
    finally:
        m._small_tree, m.format_size, m._log, m._DEBUG = real


# --- 4. the pumps ---------------------------------------------------------------
print("\n_pump_fast -- quick while results keep coming, gone when not:")
timers = []
real_timeout_add, real_sleep = m.GLib.timeout_add, m.time.sleep
m.GLib.timeout_add = lambda ms, fn, *a, **k: timers.append(ms) or len(timers)
m.time.sleep = lambda seconds: None
try:
    st = Stand(_jobs={"/x": []}, _scans_pending=0, _saves_pending=0,
               _cache_loaded=True, _pump_id=None, _pump_fast_id=None,
               _pump_fast_quiet=0, _inbox=deque(), _drain_due=False)
    bind(st, "_busy", "_pump", "_pump_fast", "_pump_start", "_drain")
    st._pump_start()
    check("queueing work starts both, the slow one as before",
          timers, [m.PUMP_INTERVAL_MS, m.PUMP_FAST_INTERVAL_MS])
    st._pump_start()
    check("more work starts no more of them", len(timers), 2)

    ticks = 0
    while st._pump_fast() == GLib.SOURCE_CONTINUE and ticks < 1000:
        ticks += 1
    check("one long measurement: the fast one stops after a few ticks",
          (ticks, st._pump_fast_id), (m.PUMP_FAST_QUIET_TICKS, None))
    check("... and the slow one goes on",
          (st._pump(), st._pump_id is not None), (GLib.SOURCE_CONTINUE, True))

    timers.clear()
    st._drain()
    check("a result brings the fast one back, and only that",
          timers, [m.PUMP_FAST_INTERVAL_MS])
    kept = True
    for _ in range(10 * m.PUMP_FAST_QUIET_TICKS):
        kept = kept and st._pump_fast() == GLib.SOURCE_CONTINUE
        st._drain()
    check("it stays for as long as results keep coming", kept, True)

    st._jobs = {}
    check("no work left: both remove themselves",
          (st._pump_fast(), st._pump()), (GLib.SOURCE_REMOVE,) * 2)
    check("... and forget their ids so they can start again",
          (st._pump_fast_id, st._pump_id), (None, None))
finally:
    m.GLib.timeout_add, m.time.sleep = real_timeout_add, real_sleep


print("\n%d failure(s)" % len(fails))
for line in fails:
    print("  " + line)
sys.exit(1 if fails else 0)
