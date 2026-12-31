#!/usr/bin/env python3
"""The mark on a total that is too low, and the sizes of plain files.

Two things the Total Size column does that need no file manager to check:

  1. A folder that could not be read completely shows "≥ 1.2 GB".  Here: when
     it does and, as importantly, when it does not (something was deleted
     during the scan, a file may not be read but its size is known); that the
     number itself is the one it always was; that the mark survives the cache
     and a restart, without changing a byte of the files that hold no marked
     folder; and that show-folder-size-index agrees with the extension about
     every folder of the same tree.
  2. Regular files show their own size, with the same sort key, so that files
     and folders sort together.  Links, pipes, sockets and devices stay blank.

Root can read everything, so a folder without permissions says nothing when
the tests run as root.  Those checks run in a child process that becomes an
ordinary user first.  Errors that permissions cannot produce are made up by
patching the calls that would raise them.

That Nautilus asks again when a file on screen has grown was seen in a real
Nautilus 46.4; it cannot be shown here.  It does so when the writer closes the
file, not before, and its own Size column waits for the same moment.

Run directly, or via tests/run-tests.sh.  Exits non-zero on failure.
"""
import contextlib
import importlib.machinery
import importlib.util
import json
import os
import pickle
import shutil
import socket
import stat
import sys
import tempfile
import threading
from collections import OrderedDict
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

fails = []


def check(label, got, want):
    ok = got == want
    print("  %-62s %s" % (label, "PASS" if ok else "FAIL"))
    if not ok:
        fails.append("%s: wanted %.600r, got %.600r" % (label, want, got))


# Before the import: the module settles on its cache directory as it loads.
CACHE = tempfile.mkdtemp(prefix="sfs-test-cache-")
os.environ["SHOW_FOLDER_SIZE_CACHE"] = CACHE

try:
    from nautilus_stub import REPO, load_extension
    m = load_extension()
except Exception as exc:
    shutil.rmtree(CACHE, ignore_errors=True)
    print("SKIP: cannot import the extension here: %r" % (exc,))
    sys.exit(0)

from gi.repository import Gio, GLib  # noqa: E402

# The script has no .py suffix, so a plain import does not find it.
_loader = importlib.machinery.SourceFileLoader(
    "show_folder_size_index", os.path.join(REPO, "show-folder-size-index"))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
index = importlib.util.module_from_spec(_spec)
_loader.exec_module(index)

Col = m.ShowFolderSizeColumn
MARK = "\u2265 "


def write(path, size):
    with open(path, "wb") as handle:
        handle.write(b"x" * size)


def marked(entries, root):
    """Which directories carry a mark, relative to `root`."""
    return sorted(os.path.relpath(path, root)
                  for path, entry in entries.items() if len(entry) > 2)


# --- 1. what an ordinary user may and may not read ---------------------------

def as_ordinary_user(function, *args):
    """What `function` returns when run by someone who is not root.

    In a forked child, which already has the modules loaded: that user may
    not be able to get at this repository.  None if it cannot be done here.
    """
    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:
        status = 1
        try:
            os.close(reader)
            if os.getuid() == 0:
                os.setgroups([])
                os.setgid(65534)
                os.setuid(65534)
            with os.fdopen(writer, "wb") as pipe:
                pickle.dump(function(*args), pipe)
            status = 0
        except BaseException as error:
            print("      (in the child: %r)" % (error,), file=sys.stderr)
        finally:
            os._exit(status)
    os.close(writer)
    with os.fdopen(reader, "rb") as pipe:
        data = pipe.read()
    _pid, status = os.waitpid(child, 0)
    return pickle.loads(data) if status == 0 and data else None


# name: (bytes, whether part of it cannot be read)
FOLDERS = {
    "readable": (1000, False),
    "locked-subfolder": (1000, True),
    "listed-not-entered": (0, True),
    "private-file": (700, False),
    "locked-itself": (0, True),
    "dangling-link": (len("nowhere"), False),
    "empty": (0, False),
    "deep": (30, True),
}
# Every directory in there that is not complete, however far up.
MARKED = [".", "deep", "deep/x", "deep/x/locked", "listed-not-entered",
          "listed-not-entered/sub", "locked-itself", "locked-subfolder",
          "locked-subfolder/secret"]
NO_ACCESS = {"locked-subfolder/secret": 0, "listed-not-entered/sub": 0o444,
             "private-file/d": 0, "locked-itself": 0, "deep/x/locked": 0}


def build(root):
    for folder in list(FOLDERS) + ["locked-subfolder/secret", "deep/clean",
                                   "listed-not-entered/sub", "deep/x",
                                   "deep/x/locked"]:
        os.makedirs(os.path.join(root, folder), exist_ok=True)
    for name, size in (("readable/a", 1000), ("locked-subfolder/a", 1000),
                       ("locked-subfolder/secret/b", 500),
                       ("listed-not-entered/sub/e", 500),
                       ("private-file/d", 700), ("locked-itself/c", 500),
                       ("deep/f", 10), ("deep/clean/g", 20),
                       ("deep/x/locked/h", 500)):
        write(os.path.join(root, name), size)
    os.symlink("nowhere", os.path.join(root, "dangling-link", "l"))
    # Whatever the umask says.
    for where, folders, files in os.walk(root):
        os.chmod(where, 0o755)
        for name in files:
            if not os.path.islink(os.path.join(where, name)):
                os.chmod(os.path.join(where, name), 0o644)
    # Deepest first, or the owner is locked out before getting there.
    for name in sorted(NO_ACCESS, key=len, reverse=True):
        os.chmod(os.path.join(root, name), NO_ACCESS[name])


def look_around(root):
    """In the child: everything the extension and the indexer say."""
    os.listdir(root)                    # raises if TMPDIR is out of reach
    for name in ("locked-itself", "deep/x/locked"):
        try:
            os.listdir(os.path.join(root, name))
        except PermissionError:
            continue
        raise RuntimeError("nothing is locked for uid %d" % os.getuid())

    seen = {"size": {}, "walk": {}, "normal": {}}
    for name in FOLDERS:
        path = os.path.join(root, name)
        seen["size"][name] = m.directory_size(path)
        seen["walk"][name] = m._measure_with_walk(path)
        try:
            seen["normal"][name] = m._measure_with_gio(path, None)
        except GLib.Error:
            seen["normal"][name] = None

    seen["full"] = full = index.index_tree(root)
    seen["each"] = {path: m.directory_size(path) for path in full}

    looked_at = []
    real_lstat = os.lstat
    os.lstat = lambda path: (looked_at.append(path), real_lstat(path))[1]
    try:
        seen["refresh"] = index.index_tree(root, known=full)
        seen["files stat-ed"] = [
            path for path in looked_at if path not in full]
        # What is in the cache right after upgrading to a version with marks.
        seen["old cache"] = index.index_tree(
            root, known={path: entry[:2] for path, entry in full.items()})
    finally:
        os.lstat = real_lstat
    return seen


print("as an ordinary user -- what is marked, and what the numbers are:")
work = tempfile.mkdtemp(prefix="sfs-test-marks-")
try:
    os.chmod(work, 0o755)
    build(work)
    seen = as_ordinary_user(look_around, work)
finally:
    # Unlocked again from the top, for when this does not run as root.
    for name in sorted(NO_ACCESS, key=len):
        with contextlib.suppress(OSError):
            os.chmod(os.path.join(work, name), 0o755)
    shutil.rmtree(work, ignore_errors=True)

if seen is None:
    print("  SKIP: cannot become an ordinary user here, or %s is out of its"
          " reach" % tempfile.gettempdir())
else:
    for name, wanted in FOLDERS.items():
        check("%s: %s" % (name, m.visible_text(
            m.cell_value(wanted[0], partial=wanted[1]))),
              seen["size"][name], wanted)
    check("the os.walk fallback says the same of every one",
          seen["walk"], FOLDERS)
    check("the numbers are those of the measurement without any marks",
          {name: total for name, total in seen["normal"].items()
           if total is not None},
          {name: total for name, (total, _partial) in FOLDERS.items()
           if name != "locked-itself"})
    check("... which has none for a folder that is itself locked",
          seen["normal"]["locked-itself"], None)

    print("\nshow-folder-size-index -- the same tree:")
    check("marks each of them, and every folder above",
          marked(seen["full"], work), MARKED)
    check("agrees with the extension about every folder there is",
          {path: (entry[1], len(entry) > 2)
           for path, entry in seen["full"].items()}, seen["each"])
    check("a refresh keeps every number and every mark",
          seen["refresh"], seen["full"])
    check("... without looking at a single file", seen["files stat-ed"], [])
    # Not the one whose files cannot be entered: a refresh does not try them.
    # The extension does, when the folder is shown.
    check("a refresh of a cache without marks adds those of locked folders",
          marked(seen["old cache"], work),
          [name for name in MARKED
           if not name.startswith("listed-not-entered")])


# --- 2. telling "cannot be read" from "is gone" ------------------------------
print("\ndirectory_size -- a file that vanishes is not one we cannot read:")


def io_error(code):
    return GLib.Error.new_literal(Gio.io_error_quark(), "made up", code)


GONE = io_error(Gio.IOErrorEnum.NOT_FOUND)
DENIED = io_error(Gio.IOErrorEnum.PERMISSION_DENIED)
UNSUPPORTED = io_error(Gio.IOErrorEnum.NOT_SUPPORTED)


@contextlib.contextmanager
def replaced(owner, **functions):
    real = {name: getattr(owner, name) for name in functions}
    for name, function in functions.items():
        setattr(owner, name, function)
    try:
        yield
    finally:
        for name, function in real.items():
            setattr(owner, name, function)


def measured(*outcomes, path="/made/up"):
    """(directory_size(), how it asked) if GIO answers with `outcomes`."""
    outcomes, asked = list(outcomes), []

    def fake(_path, _cancellable, strict=False):
        asked.append("strict" if strict else "normal")
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with replaced(m, _measure_with_gio=fake):
        return m.directory_size(path), asked


check("nothing wrong: one measurement, and no mark",
      measured(5000), ((5000, False), ["strict"]))
check("something cannot be read: the normal number, marked",
      measured(DENIED, 4000), ((4000, True), ["strict", "normal"]))
check("something vanished once: measured again, no mark",
      measured(GONE, 5000), ((5000, False), ["strict", "strict"]))
check("it vanished, and then something could not be read: marked",
      measured(GONE, DENIED, 4000),
      ((4000, True), ["strict", "strict", "normal"]))
tries = ["strict"] * (1 + m.STRICT_RETRIES)
check("things keep vanishing: the normal number, and no verdict",
      measured(*[GONE] * len(tries), 4000),
      ((4000, None), tries + ["normal"]))

with tempfile.TemporaryDirectory() as folder:
    write(os.path.join(folder, "f"), 1234)
    os.mkdir(os.path.join(folder, "sub"))
    write(os.path.join(folder, "sub", "g"), 100)
    sub = os.path.join(folder, "sub")

    check("a place GIO cannot measure at all: os.walk decides, no mark",
          measured(UNSUPPORTED, UNSUPPORTED, path=folder),
          ((1334, False), ["strict", "normal"]))

    real_scandir, real_stat = os.scandir, os.stat

    def walked(scandir_error=None, stat_error=None):
        """_measure_with_walk() with `sub` or the file in it in trouble."""
        def scandir(path):
            if scandir_error is not None and path == sub:
                raise scandir_error
            return real_scandir(path)

        def stat_(path, **options):
            if stat_error is not None and path == os.path.join(sub, "g"):
                raise stat_error
            return real_stat(path, **options)

        with replaced(os, scandir=scandir, stat=stat_):
            return m._measure_with_walk(folder)

    check("os.walk, a folder that is gone by then: no mark",
          walked(FileNotFoundError(2, "gone")), (1234, False))
    check("os.walk, a file that is gone by then: no mark",
          walked(None, FileNotFoundError(2, "gone")), (1234, False))
    check("os.walk, a folder with a disk error: marked",
          walked(OSError(5, "Input/output error")), (1234, True))
    check("os.walk, a file whose size it cannot get: marked",
          walked(None, PermissionError(13, "no")), (1234, True))

    cancelled = Gio.Cancellable()
    cancelled.cancel()
    try:
        outcome = m.directory_size(folder, cancelled)
    except GLib.Error as error:
        outcome = error.matches(Gio.io_error_quark(),
                                Gio.IOErrorEnum.CANCELLED)
    check("a cancelled measurement still raises", outcome, True)

check("a folder that is gone altogether is not marked",
      m.directory_size("/nonexistent/path/for/test"), (0, False))

# The same for real: files come and go in there while it is being measured.
with tempfile.TemporaryDirectory() as folder:
    for number in range(300):
        write(os.path.join(folder, "steady%d" % number), 10)
    stop = threading.Event()

    def churn():
        while not stop.is_set():
            for number in range(40):
                write(os.path.join(folder, "brief%d" % number), 0)
            for number in range(40):
                os.unlink(os.path.join(folder, "brief%d" % number))

    thread = threading.Thread(target=churn, daemon=True)
    thread.start()
    try:
        answers = [m.directory_size(folder) for _ in range(200)]
    finally:
        stop.set()
        thread.join()
    check("200 measurements of a folder in use: never marked",
          {partial for _total, partial in answers} <= {False, None}, True)
    check("... and every one has the right number",
          {total for total, _partial in answers}, {3000})


# --- 3. what the cell says ---------------------------------------------------
print("\ncell_value -- the mark goes between the sort key and the size:")


def in_order(values):
    """Sorted the way Nautilus does it: strcmp(), so by bytes."""
    return sorted(values, key=lambda value: value.encode("utf-8"))


GB = 1_200_000_000
check("the text", m.visible_text(m.cell_value(GB, partial=True)),
      MARK + m.format_size(GB))
check("the sort key is that of the number alone",
      m.cell_value(GB, partial=True),
      m.sort_key(GB) + MARK + m.format_size(GB))
check("an unreadable folder says at least nothing, rather than nothing",
      m.visible_text(m.cell_value(0, partial=True)),
      MARK + m.format_size(0))
check("unmarked cells are what they were",
      m.cell_value(GB), m.sort_key(GB) + m.format_size(GB))
check("Calculating... never gets a mark",
      m.cell_value(0, m.PENDING_TEXT, partial=True),
      m.cell_value(0, m.PENDING_TEXT))

mixed = [m.cell_value(size, partial=bool(place % 2)) for place, size in
         enumerate((0, 1, 999, 1000, 9900, 10 ** 6, GB, GB + 1, 12 * 10 ** 9))]
check("marked and unmarked folders sort by their numbers",
      in_order(reversed(mixed)), mixed)
check("... also with the marks the other way round",
      in_order([m.cell_value(size, partial=not place % 2) for place, size in
                enumerate((9900, 1000, 999, 1, 0))]),
      [m.cell_value(size, partial=not place % 2) for place, size in
       reversed(list(enumerate((9900, 1000, 999, 1, 0))))])

with replaced(m, NUMERIC_SORT=False):
    check("numeric_sort=0: the mark and the size, and nothing in front",
          m.cell_value(GB, partial=True), MARK + m.format_size(GB))


# --- 4. through the extension ------------------------------------------------

class Stand:
    """A bare object to stand in for the provider's `self`."""

    # As if a list is in view: see test_grid_view.py for when there is none.
    _listed, _list_in_view = True, lambda self: True
    # And there is no tracker: see test_tracker_column.py for when there is.
    _live, _left_pending = {}, ()
    _ask_tracker = lambda self, path: False         # noqa: E731
    _forget_tracked, _is_remote = _ask_tracker, _ask_tracker

    def __init__(self, **state):
        self.__dict__.update(state)


class Info:
    """Just enough of a Nautilus.FileInfo for _resolve and _on_result."""

    def __init__(self, path, scheme="file"):
        self._path, self._scheme, self.text = path, scheme, None

    def get_uri_scheme(self):
        return self._scheme

    def get_location(self):
        return SimpleNamespace(get_path=lambda: self._path)

    def get_string_attribute(self, _name):
        return self.text

    def add_string_attribute(self, _name, value):
        self.text = value


def provider(cache=()):
    """A stand-in with the state and the methods the ones below use."""
    st = Stand(_cache=OrderedDict(cache), _awaiting_reread=set(),
               _rows=OrderedDict(), _cost={}, _scanned=set(),
               _verified=OrderedDict(), _dirty_shards=set(), _queued_at={},
               _requeues={}, _jobs={}, watched=[], scanned=[],
               _schedule_save=lambda: None)
    st._watch = st.watched.append
    st._scan_tree = st.scanned.append
    st._cell_text = Col._cell_text
    for name in ("_remember_row", "_due_for_check", "_write_cell", "_nudge"):
        setattr(st, name, lambda *a, _m=getattr(Col, name): _m(st, *a))
    return st


print("\n_on_result, _resolve, _invalidate -- the mark on its way:")
with tempfile.TemporaryDirectory() as folder:
    mtime = os.lstat(folder).st_mtime_ns

    def deliver(num_bytes, partial, before=()):
        """(text in the cell, cache entry) after one result."""
        st = provider({folder: before} if before else {})
        info = Info(folder)
        st._jobs[folder] = [info]
        Col._on_result(st, folder, mtime, num_bytes, partial=partial)
        return m.visible_text(info.text), st._cache[folder]

    size = m.format_size(5000)
    check("part of it could not be read: marked, in the cell and the cache",
          deliver(5000, True), (MARK + size, (mtime, 5000, True)))
    check("everything could: neither",
          deliver(5000, False), (size, (mtime, 5000)))
    check("a folder that can be read again loses its mark",
          deliver(5000, False, (1, 4000, True)), (size, (mtime, 5000)))
    check("no verdict: the mark it had stays",
          deliver(5000, None, (1, 4000, True)),
          (MARK + size, (mtime, 5000, True)))
    check("no verdict and no mark before: none now",
          deliver(5000, None, (1, 4000)), (size, (mtime, 5000)))
    check("no verdict about a folder not seen before: none either",
          deliver(5000, None), (size, (mtime, 5000)))
    check("a failed measurement is still a blank cell",
          deliver(-1, False, (1, 4000, True)), ("", (mtime, -1)))

    def resolved(entry):
        text, path, _mtime = Col._resolve(provider({folder: entry}),
                                          Info(folder))
        return m.visible_text(text), path == folder

    check("shown from the cache, with its mark",
          resolved((mtime, 5000, True)), (MARK + size, True))
    check("... and while a new total is being measured",
          resolved((m.STALE_MTIME, 5000, True)), (MARK + size, True))
    check("an entry of two numbers has none",
          (resolved((mtime, 5000)), resolved((mtime - 1, 5000))),
          ((size, True), (size, True)))

    st = provider({folder: (mtime, 5000, True), "/plain": (7, 50)})
    Col._invalidate(st, folder)
    Col._invalidate(st, "/plain")
    check("a change on disk keeps the number and the mark",
          list(st._cache.values()),
          [(m.STALE_MTIME, 5000, True), (m.STALE_MTIME, 50)])

    def worked(outcome):
        """(bytes, verdict) handed over if directory_size() does this."""
        jobs, sent = [("measure", folder, 7, 0)], []

        def get():
            if not jobs:
                raise SystemExit
            return jobs.pop()

        def size_of(_path):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        st = Stand(_work_queue=SimpleNamespace(get=get), _on_result="result",
                   _hand_over=lambda *args: sent.append(args))
        with replaced(m, directory_size=size_of):
            with contextlib.suppress(SystemExit):
                Col._worker_loop(st)
        return [(args[3], args[-1]) for args in sent]

    check("the worker passes the verdict on, whichever it is",
          [worked((5000, verdict)) for verdict in (True, False, None)],
          [[(5000, verdict)] for verdict in (True, False, None)])
    check("... and a failure as a failure, without one",
          [worked(DENIED), worked(ValueError("made up"))],
          [[(-1, False)]] * 2)


# --- 5. the cache ------------------------------------------------------------
print("\nthe cache -- a mark survives, and costs nobody else anything:")


def on_disk():
    found = {}
    for name in os.listdir(CACHE):
        with open(os.path.join(CACHE, name), "rb") as handle:
            found[name] = handle.read()
    return found


def saved_as(entries, **kwargs):
    for name in os.listdir(CACHE):
        os.unlink(os.path.join(CACHE, name))
    if not m.save_cache(entries, **kwargs):
        fails.append("save_cache() failed")
    return on_disk()


def released_add_rows(entries, rows):
    """How 1.2.0 and everything before it reads the rows of a cache file."""
    for key, value in rows.items():
        try:
            mtime_ns, num_bytes = value
            entries[str(key)] = (int(mtime_ns), int(num_bytes))
        except (TypeError, ValueError):
            continue


def released_files(entries):
    """{file name: bytes} that 1.2.0 leaves behind for `entries`."""
    buckets = {}
    for path, (mtime_ns, num_bytes) in entries.items():
        buckets.setdefault(m.shard_for(path), {})[path] = [mtime_ns, num_bytes]
    return {"sizes-%02d.json" % shard:
            json.dumps({"format": 2, "entries": bucket}).encode("utf-8")
            for shard, bucket in buckets.items()}


check("the format number is still 2", m.CACHE_FORMAT, 2)
plain = OrderedDict(("/home/u/d%d/f%d" % (i % 40, i), (10 ** 18 + i, i * 37))
                    for i in range(500))
check("without marked folders the files are the same, byte for byte",
      saved_as(plain), released_files(plain))

some = OrderedDict(plain)
some["/home/u/d3/locked"] = (10 ** 18, 0, True)
some["/home/u/d3/partly"] = (m.STALE_MTIME, 123456, True)
files = saved_as(some)
shard = m.SHARD_TEMPLATE % m.shard_for("/home/u/d3/locked")
rows = json.loads(files[shard])["entries"]
check("a marked one is written as a third item, true",
      (rows["/home/u/d3/locked"], rows["/home/u/d3/partly"]),
      ([10 ** 18, 0, True], [m.STALE_MTIME, 123456, True]))
check("... and only its own file is any different",
      [name for name, data in released_files(plain).items()
       if files[name] != data], [shard])

loaded = m.load_cache()
check("a restart brings back every entry, marked or not",
      dict(loaded), dict(some))
check("... as the same types",
      {tuple(map(type, entry)) for entry in loaded.values()},
      {(int, int), (int, int, bool)})
check("saving what was loaded changes nothing", saved_as(loaded), files)
check("the same from a list of pairs", saved_as(list(some.items())), files)
check("the same with lists for values",
      saved_as({path: list(entry) for path, entry in some.items()}), files)

only = m.shard_for("/home/u/d3/locked")
saved_as(some)
changed = OrderedDict(some)
changed["/home/u/d3/locked"] = (10 ** 18 + 1, 10, True)
m.save_cache(list(changed.items()), shards={only})
check("saving one shard writes the mark as well",
      dict(m.load_cache()), dict(changed))

version, imported = m.read_cache_any(CACHE)
check("importing a cache folder brings its marks along",
      (version, dict(imported)), (2, dict(changed)))
check("... and so does a single file of it",
      marked(m.read_cache_file(os.path.join(CACHE, shard))[1], "/home/u/d3"),
      ["locked", "partly"])
check("the indexer can still trim it to the biggest folders",
      index._cap_cache(imported, 1, lambda _message: None),
      {"/home/u/d3/partly": (m.STALE_MTIME, 123456, True)})

released = {}
for data in on_disk().values():
    released_add_rows(released, json.loads(data)["entries"])
check("1.2.0 reads the same files, and skips only the marked folders",
      released, dict(plain))

ROWS = {"/old": [1, 2], "/marked": [3, 4, True], "/text": ["5", "6", True],
        "/three": [1, 2, 3], "/one": [1, 2, 1], "/false": [1, 2, False],
        "/null": [1, 2, None], "/four": [1, 2, True, True],
        "/letters": "ab1", "/bad": [None, 2, True], "/last": [7, 8]}
for name in os.listdir(CACHE):
    os.unlink(os.path.join(CACHE, name))
with open(os.path.join(CACHE, "sizes-05.json"), "w") as handle:
    json.dump({"format": 2, "entries": ROWS}, handle)
check("rows of two items are unmarked, and any other third item is no mark",
      dict(m.load_cache()),
      {"/old": (1, 2), "/marked": (3, 4, True), "/text": (5, 6, True),
       "/last": (7, 8)})


# --- 6. the indexer, in trouble that permissions cannot cause ----------------
print("\nindex_tree -- what is a mark and what is not:")
with tempfile.TemporaryDirectory() as root:
    root = os.path.realpath(root)
    for name in ("a/b/c", "a/other", "z"):
        os.makedirs(os.path.join(root, name))
    write(os.path.join(root, "a", "b", "c", "f"), 100)
    write(os.path.join(root, "a", "b", "g"), 10)
    write(os.path.join(root, "a", "other", "h"), 1)
    real_lstat = os.lstat
    clean = index.index_tree(root)
    check("nothing wrong: no marks", marked(clean, root), [])

    def trouble(lstat=None, scandir=None, known=None, **options):
        """index_tree() if these paths, relative to root, raise these."""
        def fake(real, errors):
            def function(path):
                error = (errors or {}).get(os.path.relpath(path, root))
                if isinstance(error, Exception):
                    raise error
                return error if error is not None else real(path)
            return function

        with replaced(os, lstat=fake(real_lstat, lstat),
                      scandir=fake(real_scandir, scandir)):
            return index.index_tree(root, known=known, **options)

    gone, denied = FileNotFoundError(2, "gone"), PermissionError(13, "no")
    above = [".", "a", "a/b"]
    check("a file whose size it cannot get marks the folders above it",
          marked(trouble(lstat={"a/b/g": denied}), root), above)
    check("... a file that is gone by then does not",
          marked(trouble(lstat={"a/b/g": gone}), root), [])
    check("a folder it cannot look at marks the folders above it",
          marked(trouble(lstat={"a/b/c": denied}), root), above)
    check("... one that is gone by then does not",
          marked(trouble(lstat={"a/b/c": gone}), root), [])
    check("a folder it cannot list is marked itself as well",
          marked(trouble(scandir={"a/b/c": denied}), root), above + ["a/b/c"])
    check("... one that is gone by then is not",
          marked(trouble(scandir={"a/b/c": gone}), root), [])

    class Listing:
        """What os.scandir() returns, with one entry that raises `error`."""

        def __init__(self, error, breaks_off):
            self._error, self._breaks_off = error, breaks_off

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def __iter__(self):
            if self._breaks_off:
                raise self._error

            def is_dir(follow_symlinks=True):
                raise self._error
            yield SimpleNamespace(name="x", is_dir=is_dir)

    check("a listing that breaks off, or an entry of unknown type: marked",
          [marked(trouble(scandir={"a/b/c": Listing(denied, breaks_off)}),
                  root) for breaks_off in (True, False)],
          [above + ["a/b/c"]] * 2)
    check("... unless that entry is gone",
          marked(trouble(scandir={"a/b/c": Listing(gone, False)}), root), [])

    info = real_lstat(os.path.join(root, "a", "b"))
    elsewhere = SimpleNamespace(st_dev=info.st_dev + 1, st_mode=info.st_mode,
                                st_size=info.st_size,
                                st_mtime_ns=info.st_mtime_ns)
    got = trouble(lstat={"a/b": elsewhere})
    check("another disk mounted inside is left out on purpose: no mark",
          (marked(got, root), os.path.join(root, "a", "b") in got),
          ([], False))

    # A refresh.  Nothing in there changed, except what is said to.
    known = trouble(lstat={"a/b/g": denied})
    check("refresh: what is reused keeps its mark",
          index.index_tree(root, known=known), known)
    write(os.path.join(root, "z", "new"), 5)
    os.utime(os.path.join(root, "z"), ns=(1, 1))
    got = index.index_tree(root, known=known)
    check("... also below a folder that is measured again",
          (marked(got, root), got[root][1]), (above, known[root][1] + 5))
    os.utime(os.path.join(root, "a", "b"), ns=(1, 1))
    check("... and a folder that is measured again can lose it",
          marked(index.index_tree(root, known=known), root), [])
    check("a full pass takes no notice of old marks",
          marked(index.index_tree(root), root), [])


# --- 7. files ----------------------------------------------------------------
print("\n_resolve -- a file shows its own size:")
with tempfile.TemporaryDirectory() as folder:
    def at(name):
        return os.path.join(folder, name)

    def cell(path, scheme="file"):
        """What a file's cell says.  Fails if anything is left behind."""
        st = provider()
        text, queue, mtime_ns = Col._resolve(st, Info(path, scheme))
        left = (queue, mtime_ns, st._cache, st._rows, st._jobs, st.scanned,
                st._dirty_shards, [p for p in st.watched
                                   if p != os.path.dirname(path)])
        if left != (None, 0, {}, {}, {}, [], set(), []):
            fails.append("%s left something behind: %r" % (path, left))
        return text

    before = len(fails)
    write(at("file"), 9900)
    write(at("nothing"), 0)
    check("a regular file, with a sort key", cell(at("file")),
          m.sort_key(9900) + m.format_size(9900))
    check("an empty one", m.visible_text(cell(at("nothing"))),
          m.format_size(0))
    write(at("file"), 1_300_000)
    check("one that grew, when asked again",
          m.visible_text(cell(at("file"))), m.format_size(1_300_000))

    os.symlink("file", at("to-file"))
    os.symlink(".", at("to-folder"))
    os.symlink("nowhere", at("to-nothing"))
    os.mkfifo(at("pipe"))
    for name in ("to-file", "to-folder", "to-nothing", "pipe", "gone"):
        check("blank: %s" % name, cell(at(name)), "")
    # A socket's path has to be short, and TMPDIR need not be.
    where = os.open(folder, os.O_RDONLY)
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind("/proc/self/fd/%d/socket" % where)
    os.close(where)
    check("blank: a socket", (stat.S_ISSOCK(os.lstat(at("socket")).st_mode),
                              cell(at("socket"))), (True, ""))
    check("blank: a device", cell("/dev/null"), "")
    check("blank: a file that is not on a file:// location",
          [cell(at("file"), scheme) for scheme in ("trash", "sftp", "recent")],
          [""] * 3)
    check("none of these is measured, cached, watched or kept as a row",
          fails[before:], [])

    folders = [m.cell_value(size, partial=mark) for size, mark in
               ((0, True), (5000, False), (10_000, False), (GB, True))]
    sizes = (1, 9900, 1_300_000)
    for size in sizes:
        write(at("size%d" % size), size)
    everything = folders + [cell(at("size%d" % size)) for size in sizes]
    check("files and folders sort together, by size",
          [m.visible_text(text) for text in in_order(everything)],
          [MARK + m.format_size(0), m.format_size(1), m.format_size(5000),
           m.format_size(9900), m.format_size(10_000),
           m.format_size(1_300_000), MARK + m.format_size(GB)])
    with replaced(m, NUMERIC_SORT=False):
        check("numeric_sort=0: just the size", cell(at("file")),
              m.format_size(1_300_000))

shutil.rmtree(CACHE, ignore_errors=True)

print("\n%d failure(s)" % len(fails))
for line in fails:
    print("  " + line)
sys.exit(1 if fails else 0)
