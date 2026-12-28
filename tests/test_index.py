#!/usr/bin/env python3
"""Does the faster index_tree still say exactly what the old one said?

show-folder-size-index was changed to read each directory in inode order and
to spend less time per file.  Neither may show in the result, so every case
here runs the current index_tree and the one it replaced -- its code is kept
below, unchanged, as the reference -- over the same tree and compares what
they return.  Where it matters, it also compares what they asked the kernel
for: a refresh is only worth having while it stats no files in unchanged
folders.

The tests may run as root, who can read everything, so the unreadable folder,
the mount point and the entries that change under the walk are produced by
patching os.scandir and os.lstat rather than on disk.

Run directly, or via tests/run-tests.sh.  Exits non-zero on failure.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import stat
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

fails = []


def check(label, got, want):
    ok = got == want
    print("  %-62s %s" % (label, "PASS" if ok else "FAIL"))
    if not ok:
        fails.append("%s: wanted %r, got %r" % (label, want, got))


try:
    from nautilus_stub import REPO, load_extension
    load_extension()
except Exception as exc:
    print("SKIP: cannot import the extension here: %r" % (exc,))
    sys.exit(0)

# The script has no .py suffix, so a plain import does not find it.
_loader = importlib.machinery.SourceFileLoader(
    "show_folder_size_index", os.path.join(REPO, "show-folder-size-index"))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
index = importlib.util.module_from_spec(_spec)
_loader.exec_module(index)


# --- the reference: _scan_dir and index_tree as they were in 1.2.0 -----------

def _old_scan_dir(path):
    subdirs, others = [], []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append(entry.name)
                    else:
                        others.append(entry.name)
                except OSError:
                    continue
    except OSError:
        pass
    return subdirs, others


_PATH, _MTIME, _SUBDIRS, _FILES, _NEXT, _TOTAL, _REUSABLE = range(7)


def old_index_tree(root, cross_mounts=False, on_progress=None, known=None,
                   progress_every=2000):
    results = {}

    try:
        root_info = os.lstat(root)
    except OSError as error:
        print("  skipping %s: %s" % (root, error), file=sys.stderr)
        return results

    root_device = root_info.st_dev

    def new_frame(path, info):
        subdirs, files = _old_scan_dir(path)
        return [path, info.st_mtime_ns, subdirs, files, 0, 0, True]

    stack = [new_frame(root, root_info)]
    scanned = 0

    while stack:
        frame = stack[-1]
        position = frame[_NEXT]

        if position < len(frame[_SUBDIRS]):
            frame[_NEXT] += 1
            child = os.path.join(frame[_PATH], frame[_SUBDIRS][position])

            try:
                child_info = os.lstat(child)
            except OSError:
                frame[_REUSABLE] = False
                continue

            if not cross_mounts and child_info.st_dev != root_device:
                frame[_REUSABLE] = False
                continue

            stack.append(new_frame(child, child_info))
            continue

        stack.pop()
        cached = known.get(frame[_PATH]) if known is not None else None

        if cached is not None and cached[0] == frame[_MTIME] \
                and frame[_REUSABLE]:
            total = cached[1]
            reused = True
        else:
            total = frame[_TOTAL]
            for name in frame[_FILES]:
                try:
                    info = os.lstat(os.path.join(frame[_PATH], name))
                except OSError:
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    total += info.st_size
            reused = False

        results[frame[_PATH]] = (frame[_MTIME], total)

        if stack:
            stack[-1][_TOTAL] += total
            if not reused:
                stack[-1][_REUSABLE] = False

        scanned += 1
        if on_progress is not None and scanned % progress_every == 0:
            on_progress(scanned, frame[_PATH])

    return results


# --- a kernel that can be told to misbehave ----------------------------------

real_scandir, real_lstat = os.scandir, os.lstat


class Listing:
    """What os.scandir returns, over a list; an exception in it is raised."""

    def __init__(self, items):
        self._items = items

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for item in self._items:
            if isinstance(item, Exception):
                raise item
            yield item


class Vanished:
    """An entry whose type is not in the listing, and which is gone."""

    name = "vanished"

    def is_dir(self, follow_symlinks=True):
        raise FileNotFoundError(2, "No such file or directory")


@contextlib.contextmanager
def patched(scandir=None, lstat=None):
    """Replace either call for a while, and record every path lstat-ed.

    `scandir` gets (path, entries) and returns the entries to give out, or
    raises.  `lstat` gets (path, info) and does the same for the result.
    """
    looked_at = []

    def fake_scandir(path):
        with real_scandir(path) as entries:
            items = list(entries)
        return Listing(scandir(path, items) if scandir else items)

    def fake_lstat(path):
        looked_at.append(path)
        info = real_lstat(path)
        return lstat(path, info) if lstat else info

    os.scandir, os.lstat = fake_scandir, fake_lstat
    try:
        yield looked_at
    finally:
        os.scandir, os.lstat = real_scandir, real_lstat


def both(root, scandir=None, lstat=None, **options):
    """((result, paths lstat-ed) of the new one, the same of the old one)."""
    answers = []
    for function in (index.index_tree, old_index_tree):
        with patched(scandir, lstat) as looked_at:
            answers.append((function(root, **options), looked_at))
    return answers


def same(label, root, ours="", **options):
    """Check that both give one answer for one set of lstats; return it.

    Of directories outside `ours` only the sizes are compared.  Any program
    may touch /tmp between the two walks, and that moves its mtime.

    The mark on a folder that could not be read completely is left out: the
    old one had none.  test_marks_and_files.py is about those.
    """
    (new, new_looks), (old, old_looks) = both(root, **options)

    def comparable(found):
        return {path: value[:2] if path.startswith(ours) else value[1]
                for path, value in found.items()}

    check(label, comparable(new), comparable(old))
    check("... from the same lstats, one each",
          sorted(new_looks), sorted(old_looks))
    return new, new_looks


def write(path, size):
    with open(path, "wb") as handle:
        handle.write(b"x" * size)


ODD_NAMES = [" ", "a b", "-rf", "new\nline", "back\\slash", "...", "~",
             "Caf\u00e9", "\u65e5\u672c", os.fsdecode(b"not\xffutf8")]


def build(root):
    """A tree with one of everything that has ever been counted wrongly."""
    for sub in ("docs/deep/deeper", "docs/empty", "music", "odd", "locked/in"):
        os.makedirs(os.path.join(root, sub))
    write(os.path.join(root, "top"), 11)
    write(os.path.join(root, "docs", "report"), 1000)
    write(os.path.join(root, "docs", "deep", "deeper", "bottom"), 4321)
    write(os.path.join(root, "locked", "in", "secret"), 77)
    for number in range(30):
        write(os.path.join(root, "music", "track%d" % number), number)
    os.symlink("report", os.path.join(root, "docs", "to-file"))
    os.symlink("../docs", os.path.join(root, "music", "to-directory"))
    os.symlink(root, os.path.join(root, "docs", "deep", "loop"))
    os.symlink("nowhere", os.path.join(root, "dangling"))
    os.link(os.path.join(root, "docs", "report"),
            os.path.join(root, "music", "same-report"))
    os.mkfifo(os.path.join(root, "music", "pipe"))
    for number, name in enumerate(ODD_NAMES):
        os.mkdir(os.path.join(root, "odd", name))
        write(os.path.join(root, "odd", name, name), 100 + number)
        write(os.path.join(root, "odd", name + "f"), 200 + number)


with tempfile.TemporaryDirectory() as root:
    root = os.path.realpath(root)      # the walk from "/" follows no links
    build(root)

    def at(*parts):
        return os.path.join(root, *parts)

    # --- 1. a full pass ------------------------------------------------------
    print("index_tree -- a full pass gives what it used to:")
    full, looks = same("nested, linked, empty and oddly named folders", root)
    check("every real directory has an entry",
          set(full), {where for where, _, _ in os.walk(root)})
    check("... of two numbers, as ever, when all of it can be read",
          {len(value) for value in full.values()}, {2})
    check("a hard link counts in each folder, a symlink its own length",
          (full[at("docs", "deep", "deeper")][1], full[at("music")][1]),
          (4321, sum(range(30)) + len("../docs") + 1000))
    check("an empty folder is zero", full[at("docs", "empty")][1], 0)
    check("names that are not UTF-8 are still found by their bytes",
          full[at("odd", ODD_NAMES[-1])][1], 100 + len(ODD_NAMES) - 1)

    # --- 2. the root's own spelling ------------------------------------------
    print("\nindex_tree -- keys follow the root as it was given:")
    slashed, _ = same("a root with a trailing slash", root + "/")
    check("... keeps it on the root and doubles none below",
          (root + "/" in slashed, at("music") in slashed, root in slashed),
          (True, True, False))

    # "/" with everything hidden except the way down to the test tree.
    def only_our_branch(path, entries):
        return [entry for entry in entries
                if (entry.path + "/").startswith(root + "/")
                or (root + "/").startswith(entry.path + "/")]

    from_top, _ = same('"/" as the root', "/", ours=root,
                       scandir=only_our_branch,
                       cross_mounts=True)
    check("... with no key starting in two slashes",
          ("/" in from_top, at("music") in from_top,
           [key for key in from_top if key.startswith("//")]),
          (True, True, []))
    with contextlib.redirect_stderr(io.StringIO()) as said:
        gone, _ = same("a root that does not exist", at("no-such"))
    check("... is empty, and says so once each",
          (gone, said.getvalue().count("skipping")), ({}, 2))

    # --- 3. the order things are read in -------------------------------------
    print("\n_scan_dir -- entries are looked at in inode order:")

    def backwards(path, entries):
        return sorted(entries, key=os.DirEntry.inode, reverse=True)

    got, looks = same("a listing in the worst order changes nothing", root,
                      scandir=backwards)
    check("... compared with the plain one", got, full)
    for what, wanted in (("files", False), ("subdirectories", True)):
        unordered = []
        for folder in full:
            inodes = [real_lstat(path).st_ino for path in looks
                      if path != root and os.path.dirname(path) == folder
                      and stat.S_ISDIR(real_lstat(path).st_mode) == wanted]
            if inodes != sorted(inodes):
                unordered.append(folder)
        check("%s are stat-ed by ascending inode in every folder" % what,
              unordered, [])

    # --- 4. things that go wrong ---------------------------------------------
    print("\nindex_tree -- trouble on the way is handled as before:")

    def locked(path, entries):
        if path == at("locked"):
            raise PermissionError(13, "Permission denied", path)
        return entries

    got, _ = same("an unreadable folder", root, scandir=locked)
    check("... counts as empty, and the rest is still measured",
          (got[at("locked")][1], at("locked", "in") in got,
           full[root][1] - got[root][1]), (0, False, 77))

    def breaks_off(path, entries):
        if path == at("music"):
            return entries[:7] + [OSError(5, "Input/output error")]
        return entries

    got, _ = same("a folder that fails half-way through its listing", root,
                  scandir=breaks_off)
    check("... keeps the part that was read",
          0 < got[at("music")][1] < full[at("music")][1], True)

    def one_vanishes(path, entries):
        return [Vanished()] + entries if path == at("docs") else entries

    got, _ = same("an entry that vanishes during the listing", root,
                  scandir=one_vanishes)
    check("... is skipped", got, full)

    def deleted(path, info):
        if path == at("docs", "report"):
            raise FileNotFoundError(2, "No such file or directory", path)
        return info

    got, _ = same("a file deleted between the listing and the lstat", root,
                  lstat=deleted)
    check("... is skipped", full[root][1] - got[root][1], 1000)

    def became_directory(path, info):
        return real_lstat(root) if path == at("docs", "report") else info

    got, _ = same("a file replaced by a directory in that moment", root,
                  lstat=became_directory)
    check("... is not counted", full[root][1] - got[root][1], 1000)

    def mounted(path, info):
        if path != at("docs", "deep"):
            return info
        return SimpleNamespace(st_dev=info.st_dev + 1, st_mode=info.st_mode,
                               st_size=info.st_size,
                               st_mtime_ns=info.st_mtime_ns)

    got, _ = same("another filesystem mounted inside", root, lstat=mounted)
    check("... is not entered", at("docs", "deep") in got, False)
    got, _ = same("... unless --cross-mounts", root, lstat=mounted,
                  cross_mounts=True)
    check("... which finds everything", got, full)

    # --- 5. progress ---------------------------------------------------------
    print("\nindex_tree -- progress is reported at the same points:")
    calls = []
    for function in (index.index_tree, old_index_tree):
        seen = []
        function(root, progress_every=3,
                 on_progress=lambda count, path, _s=seen:
                 _s.append((count, path)))
        calls.append(seen)
    check("the same counts", [count for count, _ in calls[0]],
          [count for count, _ in calls[1]])
    check("... which are every third directory",
          [count for count, _ in calls[0]], list(range(3, len(full) + 1, 3)))
    check("... each with a directory just finished",
          {path for _, path in calls[0]} <= set(full), True)

    # --- 6. refresh ----------------------------------------------------------
    print("\nindex_tree(known=...) -- a refresh reads only what changed:")

    def files_among(paths):
        return sorted(path for path in paths
                      if not stat.S_ISDIR(real_lstat(path).st_mode))

    got, looks = same("nothing changed", root, known=full)
    check("... gives the cached sizes", got, full)
    check("... and stats no files at all", files_among(looks), [])

    # One file grows in place, which a folder's mtime does not show, and one
    # folder gets a new file, which it does.
    write(at("docs", "deep", "deeper", "bottom"), 9999)
    write(at("music", "new"), 500)
    os.utime(at("music"), ns=(1, 1))        # a tick may not have passed yet

    got, looks = same("one file and one folder changed", root, known=full)
    check("... the folder is measured again, the grown file missed",
          (got[at("music")][1] - full[at("music")][1],
           got[at("docs")][1] - full[at("docs")][1],
           got[root][1] - full[root][1]), (500, 0, 500))
    check("... files are only looked at in it and the folders above it",
          {os.path.dirname(path) for path in files_among(looks)},
          {at("music"), root})
    check("... and a full pass sees both",
          same("... and a full pass agrees too", root)[0][root][1]
          - full[root][1], 500 + 9999 - 4321)

    current = index.index_tree(root)

    def no_entry(path, info):
        if path == at("docs", "deep"):
            raise PermissionError(13, "Permission denied", path)
        return info

    got, looks = same("a child that cannot be looked at", root,
                      known=current, lstat=no_entry)
    check("... makes the folders above it be measured, no others",
          {os.path.dirname(path) for path in files_among(looks)},
          {at("docs"), root})
    got, looks = same("a mount point does too", root, known=current,
                      lstat=mounted)
    check("... the same folders",
          {os.path.dirname(path) for path in files_among(looks)},
          {at("docs"), root})

    partial = {path: entry for path, entry in current.items()
               if path != at("odd")}
    got, looks = same("a folder missing from the cache", root, known=partial)
    check("... is measured from its files, its children reused",
          (got, {os.path.dirname(path) for path in files_among(looks)}),
          (current, {at("odd"), root}))

print("\n%d failure(s)" % len(fails))
for line in fails:
    print("  " + line)
sys.exit(1 if fails else 0)
