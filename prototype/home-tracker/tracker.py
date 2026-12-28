#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tracker.py -- PROTOTYPE: folder totals that follow file operations.

Not shipped, not installed and not connected to the extension.  It exists to
find out whether a small background process could replace re-scanning folders.
README.md beside this file has the measurements and the answer.

WHAT IT DOES
------------
It reads one directory tree once (the home folder by default), asks the
kernel to report every change in every directory of it (inotify), and remembers
the size of every file and the total of every directory.  After a change it
looks at the one file concerned and adds the difference to the directories
above it.  Nothing else is read again.

    tracker.py [DIRECTORY]          run, until Ctrl-C
    tracker.py --ask PATH           ask the running one for a folder's total
    tracker.py --status             ask it how it is doing

WHAT IT COUNTS
--------------
The same as the extension: the st_size of everything that is not a directory.
Links count their own length and are never followed, a hard-linked file counts
once per name, and what cannot be read is left out and makes the totals above
it "partial".  One difference, on purpose: it stops at mount points, because
another disk can come and go without inotify saying so.  Totals with a mount
point below them name it.

HOW IT STAYS RIGHT
------------------
Three rules carry all of it.

  1. An event is a reason to look, never a fact.  By the time it is read, the
     file may have changed again, so the event only says which name in which
     directory to lstat.  Looking twice or in the wrong order does no harm.
  2. A directory is watched BEFORE it is listed.  What appears earlier is in
     the list, what appears later is in the events, and what is in both is
     looked at twice.
  3. A path is only believed after checking the inode number of the directory
     it leads to.  Paths go stale: an event about a file in a/ may be read
     after a/ was renamed and another a/ took its place.  If the number does
     not match, there is a rename still to be read, and the look waits for it.

Renames of directories are matched by watch number, not by the event's cookie.
Asking for a watch on a directory that already has one returns the number it
has, which identifies it wherever it went.  So it does not matter whether the
two halves of a rename arrive together, or in which order, or at all.

The exception to rule 1 is a deletion: a name that is gone, and was not
reported again since, is gone.  Believing that saves a syscall per file.
"Moved away" cannot be believed in the same way.  When two files swap names
(renameat2 with RENAME_EXCHANGE), it is the last event for a name that exists.

SAFETY
------
Reads directories and file details, never the contents of a file.  Writes
nothing but its socket.  Requests can only read: there is none that changes
the tracker, or makes it do work it would not have done anyway.
"""

import argparse
import array
import collections
import ctypes
import errno
import json
import os
import select
import signal
import socket
import stat
import struct
import sys
import time

# --- inotify, which the standard library does not have ----------------------

IN_MODIFY = 0x2
IN_ATTRIB = 0x4
IN_MOVED_FROM = 0x40
IN_MOVED_TO = 0x80
IN_CREATE = 0x100
IN_DELETE = 0x200
IN_MOVE_SELF = 0x800
IN_UNMOUNT = 0x2000
IN_Q_OVERFLOW = 0x4000
IN_IGNORED = 0x8000
IN_EXCL_UNLINK = 0x04000000
IN_ISDIR = 0x40000000

# IN_ATTRIB is only wanted for directories: a chmod decides whether they can
# be read, and with that whether they count.  It cannot be asked for without
# also getting it for files, where it is skipped as early as possible.
# IN_EXCL_UNLINK keeps deleted files that some program still writes to quiet.
WATCH_MASK = (IN_MODIFY | IN_ATTRIB | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE |
              IN_DELETE | IN_MOVE_SELF | IN_EXCL_UNLINK)

# Not inotify's; they share the same integer.  GONE: the last thing heard
# about this name was its deletion.  CHECK: look at it, for our own reasons.
GONE = 1 << 32
CHECK = 1 << 33
# Any of these may mean that a different directory has this name now.
ARRIVAL = IN_CREATE | IN_MOVED_TO | IN_MOVED_FROM | IN_DELETE | CHECK

_libc = ctypes.CDLL(None, use_errno=True)
_EVENT = struct.Struct("iIII")
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

# --- tuning -----------------------------------------------------------------

# After looking at a round of changes, wait this long before the next round.
# A file that is written to a thousand times a second is then looked at ten
# times a second.  The first change after a quiet spell never waits.
INTERVAL_S = 0.1
# The kernel holds 16384 unread events (max_queued_events) and drops the rest,
# which costs a full re-scan.  So they are moved into our own memory, where
# they are also merged per name, at least this often while there are any.
DRAIN_S = 0.025
SLICE_S = 0.05            # work this long before seeing to requests again
RETRY_S = 0.05            # look again at a path that did not match
STALE_S = 1.0             # not explained by an event after this: look above it
LIMBO_S = 1.0             # a directory that left and has not turned up again
ROOT_RETRY_S = 5.0        # the followed directory itself is missing
LINKS_S = 1.0             # search for a file's other names, no more often
# Directories without a watch are read again this often, or 20 times as
# rarely as it takes: at most a twentieth of one processor goes into it.
RECHECK_S = 30.0
RECHECK_COST_FACTOR = 20
HOT_DIRS = 128            # directories whose files are kept unpacked
# The limit on watches is per user, and other programs need them too: the
# file manager, editors, and GNOME's own search.  One that finds none left may
# simply stop noticing changes, without a word.
WATCH_SHARE = 0.5

# --- a directory in memory ---------------------------------------------------

NEW, OK, UNREAD, UNSEARCHABLE, MOUNT, FORGOTTEN = range(6)
NOTHING, READ, READ_ALL = range(3)        # what is still to be done with it


class Dir:
    """One directory.  `total`, `bad` and `blind` include everything below.

    bad     things that could not be read
    blind   directories that are not followed, for lack of watches
    """
    __slots__ = ("name", "parent", "ino", "wd", "dirs", "files", "own",
                 "own_bad", "own_blind", "total", "bad", "blind", "state",
                 "todo")

    def __init__(self, name, parent, ino):
        self.name, self.parent, self.ino = name, parent, ino
        self.wd = -1
        self.dirs = None          # {name: Dir}, or None while there are none
        self.files = b""          # see pack_files; a dict while in use
        self.own = self.own_bad = self.own_blind = 0
        self.total = self.bad = self.blind = 0
        self.state = NEW
        self.todo = NOTHING


# A dict entry with a name, a size and an inode number costs some 200 bytes.
# Nearly all directories sit still nearly all of the time, so their files are
# kept as one bytes object: the count, the sizes, the inode numbers, then the
# names.  That is 17 bytes a file plus its name.  An unread size is -1.

def pack_files(names, sizes, inos):
    if not names:
        return b""
    return b"".join((len(names).to_bytes(4, "little"),
                     array.array("q", sizes).tobytes(),
                     array.array("Q", inos).tobytes(),
                     "\0".join(names).encode("utf-8", "surrogateescape")))


def unpack_files(blob):
    """{name: (size, inode number)}"""
    if not blob:
        return {}
    count = int.from_bytes(blob[:4], "little")
    sizes, inos = array.array("q"), array.array("Q")
    sizes.frombytes(blob[4:4 + 8 * count])
    inos.frombytes(blob[4 + 8 * count:4 + 16 * count])
    names = blob[4 + 16 * count:].decode("utf-8", "surrogateescape")
    return dict(zip(names.split("\0"), zip(sizes, inos)))


def file_count(files):
    return len(files) if isinstance(files, dict) \
        else int.from_bytes(files[:4], "little")


def is_above(upper, lower):
    while lower is not None:
        if lower is upper:
            return True
        lower = lower.parent
    return False


def default_max_watches():
    try:
        with open("/proc/sys/fs/inotify/max_user_watches") as source:
            return int(int(source.read()) * WATCH_SHARE)
    except (OSError, ValueError):
        return 8192


def read_mount_points():
    points = set()
    with open("/proc/self/mountinfo") as source:
        for line in source:
            point = line.split(" ")[4]
            for code, char in (("\\040", " "), ("\\011", "\t"),
                               ("\\012", "\n"), ("\\134", "\\")):
                point = point.replace(code, char)
            points.add(point)
    return points


class Tracker:
    """The tree, and the work that keeps it right.  One thread; see step()."""

    def __init__(self, root, max_watches=None, recheck=RECHECK_S):
        self.root_path = os.path.realpath(root)
        self.max_watches = default_max_watches() if max_watches is None \
            else max_watches
        self.recheck = recheck
        self.inotify = _libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.inotify < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        self.mount_points = read_mount_points()

        self.by_wd = {}                          # watch number: Dir
        self.pending = {}                        # Dir: {name: event bits}
        self.work = collections.deque()          # the same, being looked at
        self.to_read = collections.deque()       # directories to be listed
        self.parked = set()       # to be listed, once their path is known
        self.stale = {}           # Dir: since when its path has not matched
        self.limbo = {}           # Dir without a place: since when
        self.blind_dirs = set()
        self.mounts = set()
        self.hot = collections.OrderedDict()
        self.multi = set()        # inode numbers seen with several names
        self.linked = {}          # inode number: size, for _find_links

        self.dir_count = self.file_count = 0
        self.stats = collections.Counter()
        self.due = self.last_drain = 0.0
        self.next_links = self.next_recheck = 0.0
        self.rechecking = None    # when the present re-check began
        self.rechecked_at = None
        self.sweep_seconds = []   # the first scan, then one per overflow
        self._start_over()

    def _start_over(self):
        self.device = None
        self.root = Dir("", None, 0)
        self.dir_count += 1
        self.root_lost = False
        self.root_retry = None    # when to look for it again, if missing
        self.sweeping = time.monotonic()
        self._queue(self.root, READ_ALL)

    # -- the tree -------------------------------------------------------------

    def path(self, node):
        """Where `node` is, as far as we know.  None if it has no place."""
        names = []
        while node.parent is not None:
            names.append(node.name)
            node = node.parent
        if node is not self.root:
            return None
        names.append(self.root_path if self.root_path != "/" else "")
        names.reverse()
        return "/".join(names) or "/"

    def find(self, path):
        path = os.path.normpath(path)
        if path == self.root_path:
            return self.root
        prefix = self.root_path.rstrip("/") + "/"
        if not path.startswith(prefix):
            return None
        node = self.root
        for name in path[len(prefix):].split("/"):
            node = (node.dirs or {}).get(name)
            if node is None:
                return None
        return node

    @staticmethod
    def _add(node, size, bad, blind):
        while node is not None:
            node.total += size
            node.bad += bad
            node.blind += blind
            node = node.parent

    def _attach(self, node, parent, name):
        self.limbo.pop(node, None)
        node.parent, node.name = parent, name
        if parent.dirs is None:
            parent.dirs = {}
        parent.dirs[name] = node
        self._add(parent, node.total, node.bad, node.blind)
        if self.parked:           # some of them may be below `node`
            self.to_read.extend(self.parked)
            self.parked.clear()

    def _detach(self, node):
        """Take it out of the totals, but keep it: it may only have moved."""
        parent = node.parent
        del parent.dirs[node.name]
        if not parent.dirs:
            parent.dirs = None
        self._add(parent, -node.total, -node.bad, -node.blind)
        node.parent = None
        self.limbo[node] = time.monotonic()

    def _forget(self, top):
        """Drop `top`, which has no place any more, and everything below."""
        self.limbo.pop(top, None)
        below = [top]
        while below:
            node = below.pop()
            if node.dirs:
                below.extend(node.dirs.values())
            if node in self.pending:
                self._lose(self._written(node, self.pending[node]))
            if self.by_wd.get(node.wd) is node:
                del self.by_wd[node.wd]
                _libc.inotify_rm_watch(self.inotify, node.wd)
            self.dir_count -= 1
            self.file_count -= file_count(node.files)
            for group in (self.parked, self.blind_dirs, self.mounts):
                group.discard(node)
            for group in (self.pending, self.stale, self.hot):
                group.pop(node, None)
            # Taken apart by hand, so that nothing is left for the cycle
            # collector, which would have to visit the whole tree to find it.
            node.state, node.parent, node.dirs, node.files = \
                FORGOTTEN, None, None, b""

    def _empty(self, node, state):
        """Nothing in here counts any more, or it cannot be found out."""
        self.stale.pop(node, None)
        if self.multi:
            self.drain()
            for names in [self.pending.get(node, {})] + [
                    names for other, names in self.work if other is node]:
                self._lose(self._written(node, names))
        for child in list((node.dirs or {}).values()):
            self._detach(child)
            self._forget(child)
        self.file_count -= file_count(node.files)
        node.files = b""
        self.hot.pop(node, None)
        self._settle(node, state, 0, 1 if state == UNREAD else 0, 0)

    def _settle(self, node, state, own, bad, blind):
        node.state = state
        self._add(node, own - node.own, bad - node.own_bad,
                  blind - node.own_blind)
        node.own, node.own_bad, node.own_blind = own, bad, blind
        for group, belongs in ((self.blind_dirs, blind),
                               (self.mounts, state == MOUNT)):
            if belongs:
                group.add(node)
            else:
                group.discard(node)

    def _files(self, node):
        """The files of `node` as a dict, to be changed in place."""
        if not isinstance(node.files, dict):
            node.files = unpack_files(node.files)
            self.hot[node] = None
            if len(self.hot) > HOT_DIRS:
                old, _ = self.hot.popitem(last=False)
                rows = old.files
                old.files = pack_files(list(rows),
                                       [row[0] for row in rows.values()],
                                       [row[1] for row in rows.values()])
        else:
            self.hot.move_to_end(node)
        return node.files

    # -- reading events -------------------------------------------------------

    def drain(self):
        """Move all unread events into self.pending, merged by name."""
        while True:
            try:
                data = os.read(self.inotify, 262144)
            except BlockingIOError:
                break
            self.take(data)
            if len(data) < 200000:
                break
        self.last_drain = time.monotonic()

    def take(self, data):
        offset, end, seen = 0, len(data), 0
        by_wd, pending, unpack = self.by_wd, self.pending, _EVENT.unpack_from
        while offset < end:
            wd, mask, _cookie, length = unpack(data, offset)
            offset += 16
            raw = data[offset:offset + length]
            offset += length
            seen += 1

            if mask & IN_ATTRIB and length and not mask & IN_ISDIR:
                continue                  # a file's mode or times: no size
            node = by_wd.get(wd)
            if node is None:
                if mask & IN_Q_OVERFLOW:
                    self._overflowed()
                continue                  # or a watch that we gave up
            if not length:
                self._self_event(node, wd, mask)
                continue

            name = raw.rstrip(b"\0").decode("utf-8", "surrogateescape")
            names = pending.get(node)
            if names is None:
                names = pending[node] = {}
            names[name] = (names.get(name, 0) & ~GONE) | mask | (
                GONE if mask & IN_DELETE else 0)
        self.stats["events"] += seen

    def _self_event(self, node, wd, mask):
        """Something about a watched directory itself, not a name in it."""
        if mask & IN_IGNORED:
            # Deleted, or its disk was unmounted.  If the directory above it
            # has not said that it is gone, look.
            del self.by_wd[wd]
            node.wd = -1
            if node is self.root:
                self.root_lost = True
            elif node.parent is not None:
                names = self.pending.setdefault(node.parent, {})
                names[node.name] = names.get(node.name, 0) | CHECK
        elif node is self.root:
            if mask & IN_MOVE_SELF:
                self.root_lost = True
            elif mask & IN_ATTRIB:
                self._queue(node, READ)
        elif mask & IN_ATTRIB and node.parent is not None \
                and node.parent.wd < 0:
            # Normally the directory above reports this too, with a name.
            self._queue(node, READ)

    def _overflowed(self):
        """Events were lost, and nothing says which.  Read everything again.

        There is no cheaper way that is right.  A directory's mtime tells
        that names came or went, but not that a file in it grew, so every
        file has to be looked at anyway, and that is nearly all of the cost.
        Only the watches are kept: they are still there, and still report.
        """
        self.stats["overflows"] += 1
        self.pending.clear()
        self.work.clear()
        self.linked.clear()
        self.stale.clear()
        if self.sweeping is None:
            self.sweeping = time.monotonic()
        self._queue(self.root, READ_ALL)

    def _lose_root(self):
        """The followed directory was moved, deleted or unmounted.  Drop
        everything and begin again with whatever is at that path now."""
        self._forget(self.root)
        for node in list(self.limbo):
            self._forget(node)
        self.pending.clear()
        self.work.clear()
        self._start_over()

    # -- looking at the disk --------------------------------------------------

    def _queue(self, node, todo):
        if node.todo == NOTHING:
            self.to_read.append(node)
        node.todo = max(node.todo, todo)

    def _open(self, node):
        """(file descriptor, False) of the directory, once it is certain that
        it is this one.  (None, True) if that has to wait for more events, and
        (None, False) if it cannot be read, which is settled then."""
        path = self.path(node)
        if path is None:
            return None, True
        if path in self.mount_points and node is not self.root:
            # Known by path, not by device number: a bind mount has the same
            # number, and could even lead back to a directory above it.
            self._empty(node, MOUNT)
            return None, False
        try:
            fd = os.open(path, _OPEN_DIR)
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                self._mismatch(node)
                return None, True
            self._empty(node, UNREAD)
            return None, False
        info = os.fstat(fd)
        if node is self.root and not node.ino:
            node.ino, self.device = info.st_ino, info.st_dev
        if (info.st_dev, info.st_ino) == (self.device, node.ino):
            self.stale.pop(node, None)
            return fd, False
        os.close(fd)
        if info.st_dev != self.device and node is not self.root:
            self._empty(node, MOUNT)
            return None, False
        self._mismatch(node)
        return None, True

    def _mismatch(self, node):
        """The path leads elsewhere: there is a rename still to be read.  If
        none turns up, _look_above() finds out what happened."""
        self.stats["stale paths"] += 1
        self.stale.setdefault(node, time.monotonic())

    def _watch(self, fd):
        """The watch number for an open directory, or -1 if there is none left.

        By way of /proc/self/fd, so that the watch lands on the directory
        that was checked and not on whatever has its path a moment later.
        """
        wd = _libc.inotify_add_watch(
            self.inotify, b"/proc/self/fd/%d" % fd, WATCH_MASK)
        if wd >= 0 and wd not in self.by_wd \
                and len(self.by_wd) >= self.max_watches:
            # Asked for first and handed back, because a directory that has
            # a watch already must be recognised even when they have run out.
            # The kernel does it in the same order.
            _libc.inotify_rm_watch(self.inotify, wd)
            wd = -1
        return wd

    def read_dir(self, node):
        """List `node` and look at each file.  The directories in it follow."""
        todo, node.todo = node.todo, NOTHING
        fd, wait = self._open(node)
        if fd is None:
            if node is self.root and not node.ino:
                self.stale.pop(node, None)
                self.root_retry = time.monotonic() + ROOT_RETRY_S
            elif wait:
                node.todo = todo
                self.parked.add(node)
            return
        try:
            wd = self._watch(fd)
            known = self.by_wd.get(wd)
            if known is not None and known is not node:
                self._moved_here(known, node, todo, fd)
                return
            if wd != node.wd:
                # Also when a directory was deleted and made again with the
                # same inode number, which ext4 likes to do.
                if self.by_wd.get(node.wd) is node:
                    del self.by_wd[node.wd]
                node.wd = wd
                if wd >= 0:
                    self.by_wd[wd] = node
            self._list(node, fd, todo)
        finally:
            os.close(fd)
        self.stats["directories read"] += 1

    def _moved_here(self, known, place, todo, fd):
        """The directory at `place` is one we know from somewhere else."""
        if place is self.root or is_above(known, place):
            # Not possible, so a rename further up is still to be read.
            place.todo = todo
            self.parked.add(place)
            self._mismatch(place)
            return
        parent, name = place.parent, place.name
        self._detach(place)
        self._forget(place)
        if known.parent is not None:
            self._detach(known)
        self._attach(known, parent, name)
        self.stats["directories moved"] += 1
        if self.sweeping is not None:
            # Events were lost, and the sweep may have passed here already.
            self._queue(known, READ_ALL)
        else:
            # A chmod is reported to the directory above, by name.  This one
            # may have had another name then, or none that we follow.
            self._check_mode(known, "/proc/self/fd/%d" % fd)

    def _list(self, node, fd, todo):
        names, sizes, inos, dirs = [], [], [], {}
        bad = own = count = 0
        try:
            with os.scandir(fd) as entries:
                # In inode order, for the sake of spinning disks.  _scan_dir
                # in show-folder-size-index says why.
                entries = sorted(entries, key=os.DirEntry.inode)
        except OSError:
            entries, bad = [], 1
        for entry in entries:
            count += 1
            if not count & 1023:
                self.drain()      # a folder with 100,000 files takes a while
            try:
                if entry.is_dir(follow_symlinks=False):
                    dirs[entry.name] = entry.inode()
                    continue
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                bad += 1
                names.append(entry.name)
                sizes.append(-1)
                inos.append(entry.inode())
                continue
            if stat.S_ISDIR(info.st_mode):
                continue          # replaced just now; there will be an event
            own += info.st_size
            names.append(entry.name)
            sizes.append(info.st_size)
            inos.append(info.st_ino)
            if info.st_nlink > 1:
                self.multi.add(info.st_ino)
                self.linked[info.st_ino] = info.st_size

        self.file_count += len(names) - file_count(node.files)
        node.files = pack_files(names, sizes, inos)
        self.hot.pop(node, None)
        first = node.state == NEW
        self._settle(node, UNSEARCHABLE if bad else OK, own, bad,
                     1 if node.wd < 0 else 0)
        # "r--" on a directory: its names can be listed and nothing else.
        closed = not first and node.dirs and \
            not os.access("/proc/self/fd/%d" % fd, os.X_OK)

        for name, child in list((node.dirs or {}).items()):
            if name not in dirs:
                self._detach(child)
        for name, ino in dirs.items():
            child = (node.dirs or {}).get(name)
            if child is not None and child.ino != ino \
                    and child.state != MOUNT:
                self._detach(child)
                child = None
            if child is None:
                self._new_dir(node, name, ino)
            elif todo == READ_ALL:
                self._queue(child, READ_ALL)
            elif closed or child.state in (UNREAD, UNSEARCHABLE):
                self._queue(child, READ)

    def _new_dir(self, parent, name, ino):
        node = Dir(name, None, ino)
        self.dir_count += 1
        self._attach(node, parent, name)
        self._queue(node, READ)

    def _written(self, node, names):
        """Files with several names that were written to, or were moved away
        to be written to elsewhere, as far as `names` says."""
        if not self.multi or not node.files:
            return []
        files = node.files
        if not isinstance(files, dict):
            files = unpack_files(files)
        return [files[name][1] for name, bits in names.items()
                if bits & (IN_MODIFY | IN_MOVED_FROM) and name in files
                and files[name][1] in self.multi]

    def _lose(self, inos):
        """These can no longer be looked at here.  Look at their other names,
        where nothing was reported."""
        for ino in inos:
            self.linked[ino] = None

    def look(self, node, names):
        """Look at some names in `node`.  False if that has to wait."""
        fd = None
        if any(not bits & GONE for bits in names.values()):
            written = self._written(node, names)
            fd, wait = self._open(node)
            if fd is None:
                self._lose(written)
                return not wait
        files, children = self._files(node), node.dirs or {}
        before = len(files)
        own, bad = node.own, node.own_bad
        try:
            for name, bits in names.items():
                known, child, info = files.get(name), children.get(name), None
                size = None
                if not bits & GONE:
                    try:
                        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        size = info.st_size
                    except FileNotFoundError:
                        pass
                    except OSError:
                        size = -1

                if info is not None and stat.S_ISDIR(info.st_mode):
                    if child is None or bits & ARRIVAL \
                            or child.ino != info.st_ino:
                        if child is not None:
                            self._detach(child)
                        self._new_dir(node, name, info.st_ino)
                    elif bits & IN_ATTRIB:
                        self._check_mode(child, name, fd)
                    size = None
                elif child is not None and size != -1:
                    self._detach(child)

                # A file: take out what was known, put in what is there now.
                if known is not None:
                    if known[0] < 0:
                        bad -= 1
                    else:
                        own -= known[0]
                    del files[name]
                    if known[1] in self.multi and (
                            info is None or info.st_ino != known[1]):
                        # This name is gone, but the file may live on under
                        # another, and may have been written to just before.
                        self.linked[known[1]] = None
                if size is None:
                    continue
                if size < 0:
                    if child is None:
                        bad += 1
                        files[name] = (-1, 0)
                    continue
                own += size
                files[name] = (size, info.st_ino)
                if info.st_nlink > 1:
                    self.multi.add(info.st_ino)
                    if bits & IN_MODIFY or known is None \
                            or known[1] != info.st_ino:
                        self.linked[info.st_ino] = size
        finally:
            if fd is not None:
                os.close(fd)
        self.file_count += len(files) - before
        state = node.state
        if state in (OK, UNSEARCHABLE):
            state = UNSEARCHABLE if bad else OK
        self._settle(node, state, own, bad, node.own_blind)
        self.stats["names looked at"] += len(names)
        return True

    def _check_mode(self, child, path, parent_fd=None):
        """Read it again if we may now see more of it, or less."""
        if not os.access(path, os.R_OK, dir_fd=parent_fd):
            state = UNREAD
        elif not os.access(path, os.X_OK, dir_fd=parent_fd):
            state = UNSEARCHABLE
        else:
            state = OK
        if state != child.state:
            self._queue(child, READ)
        elif child.bad:
            # It may have been closed for a moment and be open again.  What
            # we tried to read below it meanwhile is worth another try.
            below = [child]
            while below:
                node = below.pop()
                below.extend((node.dirs or {}).values())
                if node.state in (UNREAD, UNSEARCHABLE):
                    self._queue(node, READ)

    def _look_above(self, node):
        """No event explained why the path to `node` is wrong.  Walk down from
        the top to the first directory that is not where we have it."""
        chain = []
        while node is not None:
            chain.append(node)
            node = node.parent
        if chain[-1] is not self.root:
            return
        for node in reversed(chain):
            try:
                info = os.lstat(self.path(node))
                if (info.st_dev, info.st_ino) == (self.device, node.ino):
                    continue
            except OSError:
                pass
            if node is self.root:
                self.root_lost = True
            else:
                names = self.pending.setdefault(node.parent, {})
                names[node.name] = names.get(node.name, 0) & ~GONE | CHECK
            return

    def _find_links(self):
        """A file with several names was written to under one of them.

        inotify reports the name that was used and stays silent about the
        others.  Which those are is not known either, so go over the inode
        numbers of all files.  That is a search in memory, without a syscall.
        """
        wanted, self.linked = self.linked, {}
        keys = [ino.to_bytes(8, "little") for ino in wanted]
        below = [self.root]
        while below:
            node = below.pop()
            if node.dirs:
                below.extend(node.dirs.values())
            files = node.files
            if not files:
                continue
            if not isinstance(files, dict):
                if len(keys) <= 16:
                    if not any(key in files for key in keys):
                        continue
                files = unpack_files(files)
            for name, (size, ino) in files.items():
                if ino in wanted and wanted[ino] != size:
                    names = self.pending.setdefault(node, {})
                    names[name] = names.get(name, 0) | CHECK
        self.stats["searches for links"] += 1

    # -- the main loop --------------------------------------------------------

    def step(self, budget=SLICE_S):
        """Do what is due, for about `budget` seconds.  Then return how long
        nothing has to be done, or None if there is nothing in sight."""
        stop = time.monotonic() + budget
        self.drain()
        if self.root_lost:
            self._lose_root()
        if not self.work and self.pending and time.monotonic() >= self.due:
            self.work.extend(self.pending.items())
            self.pending.clear()
        while self.work:
            node, names = self.work.popleft()
            if node.state != FORGOTTEN and not self.look(node, names):
                newer = self.pending.setdefault(node, {})
                for name, bits in names.items():
                    newer[name] = newer[name] | (bits & ~GONE) \
                        if name in newer else bits
            if not self.work:
                self.due = time.monotonic() + INTERVAL_S
            if self._interrupted(stop):
                return 0
        while self.to_read:
            node = self.to_read.popleft()
            if node.state != FORGOTTEN:
                self.read_dir(node)
            if self._interrupted(stop):
                return 0
        return self._housekeeping(time.monotonic())

    def _interrupted(self, stop):
        now = time.monotonic()
        if now - self.last_drain > DRAIN_S / 2:
            self.drain()
        return now > stop

    def _housekeeping(self, now):
        """Everything that is waiting for its time.  Returns as step() does."""
        times = []
        if self.linked:
            if now >= self.next_links:
                self._find_links()
                took = time.monotonic() - now
                self.next_links = now + max(LINKS_S, 10 * took)
            else:
                times.append(self.next_links)
        if self.pending:
            times.append(self.due)

        for node, since in list(self.stale.items()):
            if now - since > STALE_S:
                del self.stale[node]
                self._look_above(node)
        if self.root_lost:
            return 0
        waiting = [node for node in self.parked
                   if self.path(node) is not None]
        if waiting:
            self.parked.difference_update(waiting)
            self.to_read.extend(waiting)
        if waiting or self.stale:
            times.append(now + RETRY_S)

        for node, since in list(self.limbo.items()):
            # Without a watch it could not be recognised again anyway.
            if now - since > LIMBO_S or node.wd < 0:
                self._forget(node)
            else:
                times.append(since + LIMBO_S)

        if self.root_retry is not None:
            if now >= self.root_retry:
                self.root_retry, self.sweeping = None, now
                self._queue(self.root, READ_ALL)
                times.append(now)
            else:
                times.append(self.root_retry)
        elif self.sweeping is not None and not waiting:
            self.sweep_seconds.append(now - self.sweeping)
            self.sweeping = None
            # Left before the sweep and not read by it.  Should one of them
            # still turn up, it is read as a new directory.
            for node in list(self.limbo):
                self._forget(node)

        if self.rechecking is not None:
            took = now - self.rechecking
            self.rechecking, self.rechecked_at = None, now
            self.next_recheck = now + max(self.recheck,
                                          RECHECK_COST_FACTOR * took)
            self.stats["re-checks"] += 1
        if self.blind_dirs:
            if self.rechecked_at is None:
                self.rechecked_at = now         # the first scan counts as one
                self.next_recheck = now + self.recheck
            if now >= self.next_recheck:
                self.rechecking = now
                for node in self.blind_dirs:
                    self._queue(node, READ)
                times.append(now)
            else:
                times.append(self.next_recheck)
        return max(0.0, min(times) - now) if times else None

    # -- answers --------------------------------------------------------------

    def catching_up(self, node=None):
        """Whether there are changes below `node` that its total lacks."""
        node = node or self.root
        if self.sweeping is not None or self.linked or self.root_lost:
            return True
        for group in (self.pending, (item[0] for item in self.work),
                      self.to_read, self.parked):
            for other in group:
                if self.rechecking is not None and other.own_blind:
                    continue      # a routine look, not a known change
                if other.state != FORGOTTEN and is_above(node, other):
                    return True
        return False

    def _check_root(self):
        """The followed directory may have been deleted without a word: while
        some program still has it open, inotify does not report that."""
        if self.root.ino:
            try:
                info = os.stat(self.root_path)
                same = (info.st_dev, info.st_ino) == (self.device,
                                                      self.root.ino)
            except OSError:
                same = False
            if not same:
                self.root_lost = True

    def answer(self, request):
        self._check_root()
        ask = request.get("ask")
        if ask == "status":
            return self._status()
        if ask not in ("total", "totals"):
            return {"error": "ask for total, totals or status"}
        path = request.get("path")
        if not isinstance(path, str) or not path.startswith("/"):
            return {"error": "path has to be absolute"}
        node = self.find(path)
        if node is None or node.state == NEW:
            return {"error": "not a folder that is known here"}
        if ask == "total":
            return self._describe(node, path)
        rows = {}
        below = [(node, os.path.normpath(path), self._blind_above(node))]
        while below:
            node, path, above = below.pop()
            rows[path] = [node.total, node.bad, node.blind or int(above),
                          node.state]
            for name, child in (node.dirs or {}).items():
                below.append((child, path.rstrip("/") + "/" + name,
                              above or node.own_blind))
        return {"totals": rows, "catching up": self.catching_up()}

    @staticmethod
    def _blind_above(node):
        """Whether `node` could be replaced by another without us noticing."""
        while node.parent is not None:
            node = node.parent
            if node.own_blind:
                return True
        return False

    def _describe(self, node, path):
        mounts = [self.path(other) for other in self.mounts
                  if is_above(node, other)]
        if self.catching_up(node):
            status = "catching up"
        elif node.blind or self._blind_above(node):
            status = "not followed"
        elif node.bad:
            status = "partial"
        else:
            status = "exact"
        answer = {"path": path, "bytes": node.total, "status": status,
                  "partial": bool(node.bad), "unreadable": node.bad,
                  "not followed": node.blind, "other disks": mounts}
        if status == "not followed" and self.rechecked_at is not None:
            answer["seconds since checked"] = round(
                time.monotonic() - self.rechecked_at, 1)
        return answer

    def _status(self):
        blind = [self.path(node)
                 for node, _ in zip(self.blind_dirs, range(50))]
        return {
            "directory": self.root_path,
            "catching up": self.catching_up(),
            "present": self.root.state not in (NEW, UNREAD),
            "directories": self.dir_count, "files": self.file_count,
            "watches": len(self.by_wd), "most watches": self.max_watches,
            "not followed": len(self.blind_dirs),
            "some not followed": blind,
            "unreadable": self.root.bad,
            "other disks": [self.path(node) for node in self.mounts],
            "sweeps": [round(s, 3) for s in self.sweep_seconds],
            "processor seconds": round(time.process_time(), 3),
            **self.stats}

    def mounts_changed(self):
        """A disk was mounted or unmounted, which inotify does not report."""
        old, self.mount_points = self.mount_points, read_mount_points()
        for path in old ^ self.mount_points:
            if is_path_above(path, self.root_path):
                self._look_above(self.root)
                continue
            parent = self.find(os.path.dirname(path))
            if parent is not None and parent.state != MOUNT:
                names = self.pending.setdefault(parent, {})
                name = os.path.basename(path)
                names[name] = names.get(name, 0) | CHECK


def is_path_above(upper, lower):
    return (lower + "/").startswith(upper.rstrip("/") + "/")


# --- the socket --------------------------------------------------------------
#
# One JSON object per line in, one per line out.  JSON because a path may hold
# a newline, or bytes that are not UTF-8, and both survive in it.

MAX_REQUEST = 65536
MAX_CLIENTS = 32


def default_socket():
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise SystemExit("XDG_RUNTIME_DIR is not set; use --socket")
    return os.path.join(runtime, "home-tracker.sock")


class Server:
    def __init__(self, path, tracker):
        self.path, self.tracker, self.clients = path, tracker, {}
        try:
            ask(path, {"ask": "status"})
        except OSError:
            pass
        else:
            raise SystemExit("already running: %s" % path)
        try:
            if stat.S_ISSOCK(os.lstat(path).st_mode):
                os.unlink(path)           # left behind by a crash
        except FileNotFoundError:
            pass
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.setblocking(False)
        before = os.umask(0o177)          # never open to others, not even
        try:                              # between bind and chmod
            self.listener.bind(path)
        finally:
            os.umask(before)
        self.listener.listen(8)
        self.poll = select.poll()
        self.poll.register(self.listener, select.POLLIN)
        # The kernel says so here when the list of mounts changes.
        self.mountinfo = open("/proc/self/mountinfo")
        self.poll.register(self.mountinfo, select.POLLPRI)

    def wait(self, seconds, events):
        """Sleep until something happens.  `events` is whether an inotify
        event counts; if not, there are some and they are left to gather."""
        if events:
            self.poll.register(self.tracker.inotify, select.POLLIN)
        else:
            try:
                self.poll.unregister(self.tracker.inotify)
            except KeyError:
                pass
        ready = self.poll.poll(seconds and int(seconds * 1000) + 1)
        return [(fd, what) for fd, what in ready if fd != self.tracker.inotify]

    def serve(self, ready):
        for fd, what in ready:
            if fd == self.listener.fileno():
                self._accept()
            elif fd == self.mountinfo.fileno():
                self.tracker.mounts_changed()
            elif fd in self.clients:
                self._talk(fd, what)

    def _accept(self):
        try:
            client, _address = self.listener.accept()
        except OSError:
            return
        # The file mode already sees to this.  A second lock costs nothing.
        credentials = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                        struct.calcsize("3i"))
        uid = struct.unpack("3i", credentials)[1]
        if uid not in (0, os.getuid()) or len(self.clients) >= MAX_CLIENTS:
            client.close()
            return
        client.setblocking(False)
        self.clients[client.fileno()] = [client, b"", b""]
        self.poll.register(client, select.POLLIN)

    def _talk(self, fd, what):
        entry = self.clients[fd]
        client = entry[0]
        try:
            if what & select.POLLIN and not entry[2]:
                data = client.recv(MAX_REQUEST)
                entry[1] += data
                if not data or len(entry[1]) > MAX_REQUEST:
                    raise ConnectionError
                while b"\n" in entry[1]:
                    line, entry[1] = entry[1].split(b"\n", 1)
                    entry[2] += self._reply(line)
            if entry[2]:
                try:
                    entry[2] = entry[2][client.send(entry[2]):]
                except BlockingIOError:
                    pass
            elif what & (select.POLLHUP | select.POLLERR):
                raise ConnectionError
            self.poll.modify(client, select.POLLOUT if entry[2]
                             else select.POLLIN)
        except OSError:
            self.poll.unregister(client)
            client.close()
            del self.clients[fd]

    def _reply(self, line):
        # Otherwise a change of a moment ago, still unread, would be missing
        # from a total that is called exact.
        self.tracker.drain()
        try:
            request = json.loads(line)
            answer = self.tracker.answer(request) \
                if isinstance(request, dict) else {"error": "not an object"}
        except (ValueError, RecursionError):
            answer = {"error": "not JSON"}
        return json.dumps(answer).encode("ascii") + b"\n"


def ask(path, request, timeout=30):
    """Ask the tracker behind the socket `path`; the answer, as a dict."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(path)
        client.sendall(json.dumps(request).encode("ascii") + b"\n")
        chunks = []
        while not chunks or not chunks[-1].endswith(b"\n"):
            chunk = client.recv(1 << 20)
            if not chunk:
                raise ConnectionError("no answer")
            chunks.append(chunk)
    return json.loads(b"".join(chunks))


def run(root, socket_path, max_watches, recheck):
    tracker = Tracker(root, max_watches, recheck)
    server = Server(socket_path, tracker)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        while True:
            rest = tracker.step()
            # While resting between two rounds, sleep in short naps and move
            # the events over after each, so that the kernel's queue never
            # fills up.  With nothing going on, sleep until something does.
            pause = tracker.due - time.monotonic()
            if pause > 0 and rest != 0:
                nap = min(pause, DRAIN_S)
                rest = nap if rest is None else min(rest, nap)
                server.serve(server.wait(rest, events=False))
            else:
                server.serve(server.wait(rest, events=True))
    except KeyboardInterrupt:
        pass
    finally:
        os.unlink(socket_path)


def main():
    parser = argparse.ArgumentParser(description="Prototype; see README.md.")
    parser.add_argument("directory", nargs="?", default="~")
    parser.add_argument("--socket")
    parser.add_argument("--max-watches", type=int, metavar="N",
                        help="use no more than this many (default: half of "
                             "what the system allows this user)")
    parser.add_argument("--recheck", type=float, metavar="SECONDS",
                        default=RECHECK_S, help="read directories that "
                        "have no watch this often (default: %(default)s)")
    parser.add_argument("--ask", metavar="PATH")
    parser.add_argument("--status", action="store_true")
    options = parser.parse_args()
    socket_path = options.socket or default_socket()
    if options.ask or options.status:
        request = {"ask": "total", "path": os.path.realpath(options.ask)} \
            if options.ask else {"ask": "status"}
        try:
            print(json.dumps(ask(socket_path, request), indent=2))
        except OSError as error:
            raise SystemExit("no tracker behind %s (%s)"
                             % (socket_path, error))
        return
    directory = os.path.expanduser(options.directory)
    if not os.path.isdir(directory):
        raise SystemExit("not a folder: %s" % directory)
    run(directory, socket_path, options.max_watches, options.recheck)


if __name__ == "__main__":
    main()
