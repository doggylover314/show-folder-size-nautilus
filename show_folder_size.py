#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
show_folder_size.py -- a "Total Size" column for GNOME Files (Nautilus) 46.

WHAT IT DOES
------------
Nautilus' built-in "Size" column shows an item count for folders ("12 items").
This extension adds a second, optional column called "Total Size" that shows
the recursive on-disk size of a folder's contents, the same number you get
from right-click -> Properties.

Sizes come from the tracker, a small program that starts at login, reads the
home folder and the local drives once and then follows every change.  It is asked
over a Unix socket, and says so when a total on screen changes.  See
tracker/README.md.

Without it, and for folders it does not follow, such as those on other computers,
sizes are measured in the background and cached on disk, keyed by directory
mtime, so scrolling a folder list never blocks the UI and re-visiting a folder
is instant -- across restarts, not just within a session.  Directories you
visit are watched, so edits anywhere beneath them drop the stale total.  While
a folder is being measured the column shows "Calculating...".

All of that happens only while some window shows a list.  In grid view there is
no column to fill in, so nothing is measured, listed or watched; the sizes
follow by themselves shortly after you switch to list view.  (Nautilus 42 and
older get the sizes in either view.  See _list_in_view().)

"≥ 1.2 GB" means at least that much: part of the folder could not be read, so
the real total may be higher.

Regular files show their own size here.  Up to 1.2.0 they were left blank on
purpose, because Nautilus' own "Size" column already has it.  That changed so
that files and folders sort together by size, which only works if both have a
value in the same column.  It is formatted by the same GLib call Nautilus
uses, so the two columns agree.  Links, devices and the like stay blank.

SAFETY / AUDIT NOTES  (this is the whole story -- grep the file to confirm)
--------------------------------------------------------------------------
READ THIS IF YOU AUDITED AN EARLIER VERSION.  Up to and including v0.2.2 this
extension wrote nothing at all.  v0.3.0 added one written file, the size
cache.  v0.6.0 adds two more writes, both one-off, listed below.

  * Writes the size cache (see CACHE_PATH below, by default
    ~/.cache/show-folder-size-nautilus/sizes.json).  It is written atomically --
    a temporary file in the same directory, then os.replace() -- so a crash
    mid-write cannot corrupt it.  It contains directory paths, their
    modification times, their sizes in bytes, and a mark on those that could
    not be read completely.  Nothing else.  It is safe to delete at any time;
    the extension just rebuilds it.
    Set the cache path to an empty value (see CONFIGURATION) and this file is
    never written.
  * ONCE, on the first load ever, sets one GSettings key to make this column
    visible: org.gnome.nautilus.list-view default-visible-columns.  See
    _ensure_column_visible() for why a packaged schema override cannot do this
    on its own.  It happens exactly once and never reverses a later choice of
    yours.  This is a dconf write, so it lands in
    ~/.config/dconf/user like every other GNOME setting.
  * ONCE, alongside that, writes the marker file
    ~/.config/show-folder-size-nautilus-column-added, which is what makes it
    happen only once.  Create it yourself beforehand and neither write above
    ever occurs.
  * Note that the two writes above are NOT disabled by emptying the cache
    path -- that setting governs the size cache only.  To have this extension
    touch nothing at all, create the marker file and empty the cache path.
  * Reads two more GSettings keys, and listens for changes to them, to know
    whether there is a list to fill in: org.gnome.nautilus.preferences
    default-folder-viewer and org.gnome.nautilus.icon-view captions.  See
    _list_in_view().
  * All other filesystem access is reads.  Sizes come from
    Gio.File.measure_disk_usage() (the same GIO call Nautilus' own Properties
    window uses), with os.walk() + os.stat() as a fallback.  There is no
    unlink, rename, mkdir outside the cache directory, or chmod.
    (CPython itself writes a __pycache__/ bytecode directory next to this file
    when nautilus imports it, as it does for any Python module.  That is the
    interpreter, not this extension, and it is safe to delete.)
  * No network.  There is no urllib, requests, http, or DNS use.  The one
    socket is a Unix socket, $XDG_RUNTIME_DIR/show-folder-size.sock, to the
    tracker of the same user; see _Tracker.  It is sent the paths of the folders
    on screen and answers with their sizes.
  * No subprocesses.  There is no os.system, subprocess, popen, exec*, or
    fork.  Nothing external is invoked.
  * No symlink following.  GIO does not descend into symlinked directories,
    and the os.walk fallback passes followlinks=False and skips symlinks, so
    there are no link loops and no directory tree is counted twice.
  * Hard links ARE counted once per link, not once per inode, so a file with
    two names inside the tree contributes its size twice.  That is what
    Gio.File.measure_disk_usage() does (verified by measurement, not assumed),
    and therefore what the Properties window reports, so this follows it --
    see "Follow the host" below.  It is also why the os.walk fallback and
    show-folder-size-index no longer de-duplicate by (st_dev, st_ino): they
    used to, which made a pre-indexed folder disagree with the same folder
    measured live.  `du` de-duplicates, so totals here can exceed `du`.
  * Imports are stdlib + PyGObject only: os, stat, sys, json, queue, socket,
    tempfile, threading, time, zlib, collections, gi (GObject/GLib/Gio/Nautilus).  No
    third-party dependencies.

The only side effects are: CPU/IO from directory traversal, memory for the
result cache (bounded, see CACHE_LIMIT), inotify watches (bounded, see
MONITOR_LIMIT and DEEP_WATCH_LIMIT), a 20ms timer that runs only while a
measurement is outstanding (see _pump) and a 2ms one that runs only while
measurements are finishing (see _pump_fast), the one cache file above, and
the text drawn in the column.  While every window is in grid view, all of it
stops except writing the cache file, for what was measured before.

CONFIGURATION
-------------
Where the cache lives, in order of precedence:

  1. the SHOW_FOLDER_SIZE_CACHE environment variable
  2. cache_dir= in ~/.config/show-folder-size-nautilus.conf
  3. cache_dir= in /etc/show-folder-size-nautilus.conf   (set by the .deb installer)
  4. $XDG_CACHE_HOME/show-folder-size-nautilus, i.e. ~/.cache/show-folder-size-nautilus

Setting any of them to the empty string disables the on-disk cache entirely:
nothing is written, and sizes are remembered only for the current session.

The same config files also hold:

  numeric_sort=0    turn off the invisible sort key, so the column sorts
                    alphabetically again.  On by default.  See "sorting".
  tracker=0         do not start or ask the tracker; measure instead.

WHY IT IS BUILT THIS WAY (three bugs' worth of hard-won detail)
--------------------------------------------------------------
* Sizes are formatted with GLib.format_size(), which is exactly what Nautilus
  uses for its own Size column.  That means base-10 units (kB/MB/GB, so 1 GiB
  reads as "1.1 GB") and correct localisation.  An earlier version hardcoded
  base-1024 with "KB" labels, which disagreed with the built-in Size column on
  every single file.  Follow the host, don't invent a convention.

* Measurement uses Gio.File.measure_disk_usage() rather than a Python walk.
  It is faster, and it releases the GIL properly -- four concurrent
  measurements take 0.14s against 0.11s for one, and a measuring worker
  leaves the main thread running Python at full speed.  (An earlier revision
  of this comment claimed GIL contention from os.walk was starving Nautilus'
  main thread.  That was measured badly and overstated: the speed is the
  honest reason, not the contention.)

  How MUCH faster depends on the tree, and the honest range is narrower than
  this comment used to claim.  Recorded measurements: 189 GB / 314k files at
  0.8s against 4.9s, about 6x; a 6.5 GB cache directory at 0.129s against
  0.276s, about 2x.  Both warm.  Treat 2x as the number to expect and 6x as
  the good case, not the other way round -- and note that any comparison
  where one method runs first against a cold page cache is measuring the
  disk, not the method.  That mistake was in this file's own self test until
  v1.0.0 and it reported a 68x difference in the WRONG direction.

* Results are posted to the main thread with GLib.idle_add() at
  PRIORITY_DEFAULT, NOT PRIORITY_DEFAULT_IDLE.  A busy Nautilus main loop can
  defer idle-priority callbacks more or less forever; that starvation is the
  likeliest reason early versions left folders on "Calculating..." with the
  walk long since finished.  One callback handles everything that has piled
  up, a few milliseconds' worth at a time (see _drain).

* Delivery NEVER returns OperationResult.IN_PROGRESS.  Every update returns
  COMPLETE immediately -- with the real size if we know it, otherwise with the
  "Calculating..." placeholder -- and when the measurement lands we write the
  attribute again with the number in it.  add_string_attribute() stores the
  value where the cell reads it from and signals that the file changed, which
  redraws and re-sorts the row; that is all it takes.

  This is the third delivery design in this file, so it is worth writing down
  why the obvious one is not used.  The asynchronous protocol
  (return IN_PROGRESS, keep the operation handle, later call
  info_provider_update_complete_invoke()) is the documented approach and looks
  correct, but in practice the completion never reached the view here: a
  100 GB folder measured in well under a second and still sat on
  "Calculating..." indefinitely.  Worse, an IN_PROGRESS that never completes
  is unrecoverable -- Nautilus is left waiting on a promise nothing will keep,
  and there is no timeout.  Returning COMPLETE cannot wedge anything: the
  worst case is a stale-looking cell that the next refresh fixes.  Given a
  choice between a protocol that is theoretically righter and one that
  degrades safely when it goes wrong, take the one that degrades safely.

  Because nothing ever returns IN_PROGRESS, Nautilus has no operation to
  cancel, so cancel_update() has nothing to do and the measurement Cancellable
  that used to hang off it is gone with it.

* What was written is read back (see _on_result), and only if it is not there
  do we call FileInfo.invalidate_extension_info(), which makes Nautilus ask us
  for the value again.  This used to be done for every folder, and it doubled
  the work: two questions from Nautilus per folder, the second one answered
  with the text the cell already had.  The same goes for a folder that changed
  while it was being measured, where asking again is what gets it re-measured.

  That invalidate is retried a few times (see REFRESH_ATTEMPTS).  Retrying
  stops the moment Nautilus asks for the value again -- a cache hit clears the
  key -- so this self-terminates rather than looping.  It exists because a
  single invalidate proved unreliable in earlier versions, and a folder that
  silently never updates is worse than one extra no-op refresh.

* The cache stores byte counts, not formatted strings.  Formatting depends on
  the user's locale, and a cache written under one locale must not force stale
  text on another.

* Filesystem monitoring watches directories with GIO, but a watch only reports
  changes to a directory's *direct* children -- there is no recursive watch on
  Linux, and putting one on every subdirectory would exhaust the inotify limit
  on any real disk.  So when a watched directory changes, the cached total for
  that directory AND for every one of its ancestors is marked out of date,
  because a file written three levels down changes all of their totals, and
  any of those folders that is on screen is re-measured and redrawn.

  What gets watched: every folder shown as a row, and -- if its whole tree
  has at most DEEP_SCAN_LIMIT directories -- every directory inside it too.
  Small trees are where people are actively putting files; big ones are where
  a watch per directory would spend the inotify budget fastest.  Both sets
  are bounded (MONITOR_LIMIT, DEEP_WATCH_LIMIT) and evicted
  least-recently-used.

KNOWN LIMITATIONS (by design, called out so they don't surprise you)
--------------------------------------------------------------------
* Nautilus' built-in "Size" column cannot be hidden by an extension.  If you
  want only this one, untick "Size" yourself in Visible Columns.
* Uninstalling cannot un-tick this column.  Enabling it writes a dconf value
  belonging to your account rather than to the package, so removing the
  package leaves it set.  Untick it, or run
  `gsettings reset org.gnome.nautilus.list-view default-visible-columns`.
* Deep changes inside a BIG folder (more than DEEP_SCAN_LIMIT directories)
  are only noticed at its top level.  Change a file two levels below such a
  folder and its total is not updated live.  It is re-measured when next
  shown (see REVALIDATE_MIN_S), so going back to it or pressing Ctrl+R after
  30 seconds recounts it.  Small folders are watched all the way down and
  update on their own.
* Clicking any column header, not only this one, can leave the list scrolled
  a few rows down instead of at the top.  That is Nautilus, with or without
  this extension: after a sort it keeps its invisibly focused row in view,
  which is the first row of the PREVIOUS order.  Nautilus issue #2804, open
  since 2023 and still reproducible on Nautilus 50.1.
* Clicking the "Total Size" header sorts numerically, but not because the
  extension API offers a way to say so -- it does not.  Nautilus compares the
  strings an extension gives it with strcmp() and draws those same strings, so
  each value is prefixed with a fixed-width key made of characters that take
  up no space when drawn.  See "sorting" below for the whole story, including
  how to switch it off (numeric_sort=0) if it ever renders wrongly.
* Totals are apparent size (sum of file sizes), not allocated blocks, so they
  differ slightly from `du` on sparse files, and hard-linked files are counted
  once per link rather than once per inode, so they can exceed `du` on trees
  that use hard links heavily.  Both match the Properties window.
* Measurement crosses mount points, so a folder containing a mounted volume
  includes that volume's contents.
* Only local ("file://") locations are measured; other URI schemes get a blank
  cell rather than a very slow recursive walk over the network.

DEBUGGING
---------
Tracing goes to stderr and can be switched on two ways:

  * SHOW_FOLDER_SIZE_DEBUG=1 in nautilus' environment -- but note this is
    easy to lose: nautilus is D-Bus activated, so `SHOW_FOLDER_SIZE_DEBUG=1
    nautilus` often just hands your request to a nautilus that is already
    running with a different environment, and the variable never arrives.
  * creating the marker file ~/.config/show-folder-size-nautilus-debug (its contents
    are irrelevant; only its existence is checked, and only at import).  This
    survives however nautilus happens to get started, which makes it the
    reliable option.

Either way the output lands in the session journal, so with the marker file in
place just run:

    journalctl --user -f | grep show-folder-size

Install:  ~/.local/share/nautilus-python/extensions/show_folder_size.py
Requires: nautilus-python (python3-nautilus) for libnautilus-extension 4.0.
"""

import json
import os
import queue
import socket
import stat
import sys
import tempfile
import threading
import time
import zlib
from collections import OrderedDict, deque

import gi

# --- picking the libnautilus-extension ABI ----------------------------------
#
# This file used to pin "4.0", which meant it did not load AT ALL on any other
# ABI -- not a degraded column, no column, and no error anyone sees without
# turning tracing on first.  There are three ABIs in the wild, and a fixed
# string is wrong on two of them:
#
#     Nautilus 3.x - 42   ABI 3.0   libnautilus-extension.so.1
#     Nautilus 43 - 48    ABI 4.0   libnautilus-extension.so.4
#     Nautilus 49 - 50    ABI 4.1   libnautilus-extension.so.4
#
# So the list is not hardcoded: ask gi which ones are actually installed and
# take the newest.  A future 4.2 or 5.0 then works with no edit here, which a
# list would not -- the 4.1 bump is exactly the case a "4.0, 3.0" list missed.
#
# Verified across the .gir shipped by Nautilus 3.36, 42.6, 46.0, 48.0, 49.0
# and 50.2.2: every symbol this file uses (ColumnProvider.get_columns,
# InfoProvider.update_file_info/cancel_update, Column and its name/attribute/
# label/description/xalign properties, OperationResult.COMPLETE, and FileInfo
# add_string_attribute/get_string_attribute/get_uri_scheme/get_location/
# invalidate_extension_info)
# is present and unchanged in all six.  That is what makes "newest wins" safe:
# there is no version-conditional code below, because there is no difference
# to condition on.
#
# Then executed, not just read: the whole registration path -- this Column
# constructor call, the xalign property, subclassing both interfaces,
# instantiating the provider, calling get_columns() -- was run against the
# real so.1 from Nautilus 42.6 and the real so.4 from 50.2.2, and passed on
# both.  What that still does NOT cover is a running file manager, so the
# README claims "registers cleanly" for 3.0 and 4.1 rather than "works".
NAUTILUS_ABI_FALLBACK = ("4.1", "4.0", "3.0")

# ABI 3.0 and 4.x are different shared libraries, and loading the wrong one
# inside a running file manager registers our GObject types against a library
# nautilus is not using -- the provider is simply never recognised.  When both
# typelibs are installed (a leftover gir1.2-nautilus-3.0 after an upgrade, or
# a dev box), "newest" would be the wrong answer.  nautilus has already loaded
# its own copy by the time an extension is imported, so /proc/self/maps says
# authoritatively which one is correct.  4.0 and 4.1 share so.4 and cannot be
# told apart this way, but they never coexist: same file, same package.
_ABI_SONAME = {"3.0": "libnautilus-extension.so.1"}
_DEFAULT_SONAME = "libnautilus-extension.so.4"


def _abi_sort_key(version):
    """Key for a reverse sort: newest first, anything unparseable last.

    Tuples of ints, not strings: "10.0" has to beat "9.0", and it does not
    if you compare them as text.  The leading 1/0 is what keeps a version
    that does not parse at the bottom AFTER the reverse, which is why the
    sort is reverse=True rather than sort-then-reverse -- reversing a list
    ordered by an ascending key flips that marker too, and puts the garbage
    entry first.
    """
    try:
        return (1, tuple(int(part) for part in version.split(".")))
    except ValueError:
        return (0, ())


def _loaded_soname():
    """Which libnautilus-extension the host process already has open."""
    try:
        with open("/proc/self/maps", "r") as handle:
            maps = handle.read()
    except OSError:
        return None                       # not Linux, or /proc not mounted
    for soname in set(_ABI_SONAME.values()) | {_DEFAULT_SONAME}:
        if soname in maps:
            return soname
    return None                           # not nautilus: the indexer, a test


def _pick_nautilus_abi():
    try:
        from gi import Repository
        found = list(Repository.get_default().enumerate_versions("Nautilus"))
    except Exception:                     # very old pygobject, or no gi at all
        found = []
    for version in NAUTILUS_ABI_FALLBACK:
        if version not in found:
            found.append(version)         # try it anyway; require_version rules
    found.sort(key=_abi_sort_key, reverse=True)

    loaded = _loaded_soname()
    if loaded is not None:
        # Reorder, do not filter.  The candidates include guesses from the
        # fallback list that may not be installed, so a filter can leave a
        # list whose only entry does not load -- and then we would raise
        # ImportError on a machine that had a perfectly good typelib.
        # Preferring the ones matching the loaded library gets the same
        # answer whenever it matters and degrades to "newest" when it does not.
        found.sort(key=lambda v:
                   _ABI_SONAME.get(v, _DEFAULT_SONAME) != loaded)

    for version in found:
        try:
            gi.require_version("Nautilus", version)
        except ValueError:
            continue
        return version
    return None


NAUTILUS_ABI = _pick_nautilus_abi()

if NAUTILUS_ABI is None:
    raise ImportError(
        "no libnautilus-extension typelib found. Install nautilus-python: "
        "python3-nautilus on Debian, Ubuntu and openSUSE, nautilus-python on "
        "Fedora and Arch. The .deb and .rpm depend on it already, so this "
        "only comes up when the extension was copied in by hand.")

from gi.repository import Gio, GLib, GObject, Nautilus  # noqa: E402

__version__ = "1.2.0"

# --- tunables ---------------------------------------------------------------

COLUMN_ID = "NautilusPython::total_size"
ATTRIBUTE = "total_size"
COLUMN_LABEL = "Total Size"
PENDING_TEXT = "Calculating..."

WORKER_COUNT = 4          # background threads driving the measurement
# Raised from 20000 in v1.0.0 because 20000 was too small to hold one real
# home directory: a test machine's had 46,686 directories in it, so every
# login index measured the lot and then threw away 57% of the result,
# announcing that it had. A cap that fires on ordinary use is not a safety
# limit, it is a bug with a log line.
#
# Then raised again to 1000000 by request. Measured at that size, on a cache
# averaging 120-character paths: a 158 MB file, 80 MB resident, 2.6s to
# serialise and 1.9s to load. Two things had to change first, because at
# 20000 entries they were invisible and at 1000000 they are not:
#
#   * the save snapshot moved off the GTK main thread (see _save)
#   * the initial load moved off it too (see _load_cache_worker)
#
# Anyone finding this file slow to load should turn it DOWN with max_entries=
# in the config rather than assuming a big number is free. It is affordable,
# not free.
CACHE_LIMIT = 1000000     # max remembered entries, one per folder
MAX_ENTRIES_KEY = "max_entries"   # config override, see the indexer
REFRESH_ATTEMPTS = 4      # how many times to nudge Nautilus to re-read a value
REFRESH_INTERVAL_MS = 750
WATCHDOG_INTERVAL_S = 5   # how often to look for lost work
STUCK_SECONDS = 45        # a measurement taking this long was lost, not slow
STRICT_RETRIES = 2        # if something vanished meanwhile, see directory_size
REQUEUE_LIMIT = 2         # give up rather than pile duplicates onto the queue
MONITOR_LIMIT = 256       # max directories watched at once (inotify is finite)
# Watches BELOW the folders on screen, so a file landing in Downloads/X/sub/
# updates X's total while you are looking at Downloads.  A folder is watched
# all the way down only if its whole tree has at most DEEP_SCAN_LIMIT
# directories; anything bigger keeps just the one watch on itself.  Small
# trees are where people are actively putting files, and a big tree is the
# case where one watch per directory would spend the inotify budget fastest.
DEEP_SCAN_LIMIT = 32      # directories per folder, beyond which: top only
DEEP_WATCH_LIMIT = 512    # total watches below displayed folders (LRU)
# A changed folder is re-measured no more often than this, nor more often than
# REFRESH_COST_FACTOR times as long as its last measurement took.  The second
# bound is what stops a long download into a large folder from keeping one
# worker permanently busy re-measuring it.  Both count from the folder's last
# measurement, so the first change after a quiet spell shows right away.
REFRESH_MIN_MS = 1000
REFRESH_COST_FACTOR = 4
REFRESH_MAX_MS = 30000
REFRESH_GROUP_MS = 100    # wait this long for the rest of a burst of changes
# Watches are created in batches, a moment after they are asked for.  Opening a
# folder with thousands of subfolders asks for thousands, one row at a time,
# and all but the last MONITOR_LIMIT are evicted again within the same second.
# Creating each one at once cost up to half a second of a frozen window.
# The first few are still created at once, so that in an ordinary folder there
# is no moment between measuring a row and watching it.
WATCHES_AT_ONCE = 64      # this many right away, then...
WATCH_DELAY_MS = 50       # between batches, and before the first
WATCH_BUDGET_S = 0.008    # main-thread time one batch may take
# A cached total that is known to be out of date, but still worth showing
# while its replacement is measured.  No real directory has this mtime, so it
# can never be served as a cache hit, and the loader already reads it.
STALE_MTIME = -1
# A cached total is trusted for the folder's mtime, and a folder's mtime only
# moves when its DIRECT contents change.  Delete something two levels down
# while nothing is watching and the total above it would be served, wrong, for
# ever -- across restarts, since the cache is on disk.  So a cached total is
# shown at once but re-measured in the background the first time a folder is
# shown in each Nautilus session, and again when it is shown after more than
# REVALIDATE_MIN_S (or REFRESH_COST_FACTOR times its last measurement, if
# that is longer).  The second bound keeps a big folder from being re-walked
# on every visit.
REVALIDATE_MIN_S = 30
VERIFIED_LIMIT = 100000   # folders whose last check time is remembered (LRU)
# While any background work is outstanding, the main thread briefly lets go of
# the GIL this often, for this long, so worker threads can run.  See _pump.
PUMP_INTERVAL_MS = 20
PUMP_SLEEP_S = 0.001
# And this often on top of that while measurements keep finishing, until this
# many ticks have gone by without one.  See _pump_fast.
PUMP_FAST_INTERVAL_MS = 2
PUMP_FAST_QUIET_TICKS = 10
# How long the main thread may spend on finished work in one go, before it
# sees to input again.  See _drain.
DRAIN_BUDGET_S = 0.008
SAVE_DELAY_S = 10         # quiet period before the cache is written to disk
# How long after a window switched its view to look whether there is still a
# list.  Nautilus is in the middle of switching when it changes the setting.
VIEW_SWITCH_MS = 100
# Folders shown in grid view are remembered weakly.  Look for ones that are
# gone when there are this many, and then when there are twice as many as
# turned out to be left.
UNSEEN_PRUNE_AT = 1000

# The tracker (tracker/tracker.c) follows every change on the local drives and
# knows each total at once.  It is asked over a socket; without it, or for what
# it does not follow, folders are measured as they always were.
TRACKER_NAME = "show-folder-size-tracker"
TRACKER_ENV_VAR = "SHOW_FOLDER_SIZE_TRACKER"    # another socket, or "" for none
TRACKER_KEY = "tracker"   # config: 0 for never
TRACKER_RETRY_S = 5       # how often to look whether it is there
TRACKER_WAIT_S = 1.0      # it answers in a millisecond; if not, measure
TRACKER_RESCAN_S = 4.0    # it lost track and reads everything again: wait this
TRACKED_LIMIT = 2000      # rows it is asked about at once

# Folders on other computers.  Nothing reports what those change, so these are
# measured again now and then for as long as they are on screen.
REMOTE_CHECK_S = 30
REMOTE_COST_FACTOR = 20   # or this many times as long as measuring takes
REMOTE_FILESYSTEMS = frozenset((
    "nfs", "nfs4", "cifs", "smb3", "smbfs", "ncpfs", "afs", "ceph", "coda",
    "9p", "virtiofs", "vboxsf", "prl_fs", "davfs", "lustre", "gfs2", "ocfs2",
    "orangefs", "beegfs"))
WORKER_BACKOFF_S = 0.1    # pause after an unexpected worker error, see below

CACHE_ENV_VAR = "SHOW_FOLDER_SIZE_CACHE"

CONFIG_FILES = (
    os.path.join(os.path.expanduser("~"), ".config",
                 "show-folder-size-nautilus.conf"),
    "/etc/show-folder-size-nautilus.conf",
)

# This project was called nautilus-total-size up to 0.4.0, and that name is in
# the paths, not just the package: an upgrade from it has to be able to find
# the cache it left behind, or the user silently loses however long they spent
# indexing.  Kept as data rather than folded into the loops below, because the
# only thing that makes these paths special is history.
LEGACY_CACHE_NAME = "nautilus-total-size"
LEGACY_CONFIG_FILES = (
    os.path.join(os.path.expanduser("~"), ".config",
                 "nautilus-total-size.conf"),
    "/etc/nautilus-total-size.conf",
)

# Setting an environment variable from a program does not affect any other
# process, and this project already learned the hard way that a shell-set
# variable never reaches nautilus, which is D-Bus activated (see DEBUGGING
# above).  The one place a variable CAN be set so that a D-Bus activated
# process inherits it is systemd's user environment generator directory: the
# user manager reads it at login and applies it to everything it starts.
# It therefore needs a fresh login, and it OVERRIDES the config file, being
# first in the precedence list -- both of which the setup window says out loud
# before writing anything here.
ENVIRONMENT_D_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or
    os.path.join(os.path.expanduser("~"), ".config"),
    "environment.d", "60-show-folder-size-nautilus.conf")


def read_config_value(name, files=None):
    """First `name=` value from the user config, else the system one.

    Returns None when the key is in neither file, which is deliberately
    distinct from the key being present and empty: "" is an explicit "off"
    (no cache, no autostart directories) and must not be confused with "the
    admin never said".  Read-only: this only ever opens files for reading.

    Shared with show-folder-size-index and show-folder-size-setup so that all
    three agree on what the config files mean.  Two parsers for one file
    format is how they drift apart.

    `files` overrides which config files are consulted, which is what lets the
    upgrade path read the pre-0.5.0 ones by the same rules.
    """
    for config_path in (files if files is not None else CONFIG_FILES):
        try:
            with open(config_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    if key.strip() == name:
                        return value.strip()
        except OSError:
            continue
    return None


def _configured_cache_dir():
    """Resolve the cache directory.  '' anywhere means 'do not cache to disk'.

    Precedence: environment, then user config, then system config (which is
    what the .deb installer writes), then the XDG default.
    """
    from_env = os.environ.get(CACHE_ENV_VAR)
    if from_env is not None:
        return from_env.strip()

    configured = read_config_value("cache_dir")
    if configured is not None:
        return os.path.expanduser(configured)

    xdg = os.environ.get("XDG_CACHE_HOME") or \
        os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(xdg, "show-folder-size-nautilus")


CACHE_DIR = _configured_cache_dir()

# The cache is SHARDED across this many files, sizes-00.json to sizes-99.json,
# so that saving a handful of new measurements rewrites one small file instead
# of the whole cache.  At CACHE_LIMIT the single-file version rewrote 158 MB
# every time a few folders were measured, which is pointless disk traffic and
# real wear on an SSD.
#
# A shard file is only created once something hashes into it, so a small cache
# is a few small files rather than a hundred near-empty ones.
SHARD_COUNT = 100
SHARD_TEMPLATE = "sizes-%02d.json"

# The pre-shard single file.  Still read, so upgrading does not lose the cache,
# and still what CACHE_PATH points at, because "is caching switched on" is
# checked against it all over this project.
CACHE_PATH = os.path.join(CACHE_DIR, "sizes.json") if CACHE_DIR else ""


def shard_for(path):
    """Which shard a directory's entry belongs in.

    Keyed on the PARENT directory rather than on the path itself, and that is
    the whole point rather than an implementation detail.  Changes cluster by
    location -- you open a folder and its children get measured together -- so
    keying on the parent puts all of those in one shard and a save rewrites
    one file.  Hashing the full path would spread siblings evenly over all 100
    shards, so measuring one folder would dirty most of them and rewrite very
    nearly everything, which is the cost this exists to avoid.

    zlib.crc32 rather than hash(): hash() of a str is salted per process, so
    the shard a path belongs to would change every time nautilus restarted and
    every entry would be written to one file and then looked for in another.
    crc32 is stable, fast, and its distribution is fine for buckets.
    """
    return _shard_of_parent(os.path.dirname(path) or path)


def _shard_of_parent(parent):
    """The hash behind shard_for(), for callers that have the parent."""
    return zlib.crc32(parent.encode("utf-8", "surrogateescape")) % SHARD_COUNT


def shard_path(index):
    return os.path.join(CACHE_DIR, SHARD_TEMPLATE % index) if CACHE_DIR else ""
# Bumped to 2 in v1.0.0.  The on-disk shape did not change; what a byte count
# MEANS did.  A cache written before then may hold totals that de-duplicated
# hard links and ignored symlink sizes, and nothing would ever correct them --
# entries are keyed by directory mtime, and fixing how we count does not touch
# any directory's mtime, so a wrong number would sit there being served as a
# cache hit indefinitely.  A format bump makes load_cache() discard the lot and
# measure again, which is the only way those entries ever get fixed.
CACHE_FORMAT = 2

# --- autostart -------------------------------------------------------------
#
# The extension itself does nothing with these; it owns them because it is the
# module both show-folder-size-index and show-folder-size-setup already import,
# and one of them writes the file the other reads.  A filename agreed in two
# places is a filename that will disagree in one of them eventually.
#
# The .deb ships the system-wide entry in /etc/xdg/autostart.  Per the XDG
# autostart spec a file of the SAME NAME in ~/.config/autostart replaces it,
# so switching it off for one account means writing that name there with
# Hidden=true -- not deleting anything owned by the package, which a normal
# user cannot do anyway.

AUTOSTART_DESKTOP_NAME = "io.github.doggylover314.ShowFolderSizeIndex.desktop"
AUTOSTART_SYSTEM_PATH = os.path.join("/etc/xdg/autostart",
                                     AUTOSTART_DESKTOP_NAME)
AUTOSTART_USER_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or
    os.path.join(os.path.expanduser("~"), ".config"),
    "autostart", AUTOSTART_DESKTOP_NAME)

# Colon-separated, like PATH.  Absent means "not configured" and the indexer
# falls back to the home directory; empty means "the user chose nothing".
AUTOSTART_DIRS_KEY = "autostart_dirs"

_DEBUG_MARKER = os.path.join(
    os.path.expanduser("~"), ".config", "show-folder-size-nautilus-debug")

# The marker file is checked because the environment variable is unreliable:
# nautilus is D-Bus activated, so the variable frequently never reaches the
# process that actually loads this extension.  os.path.exists() is a read.
_DEBUG = bool(os.environ.get("SHOW_FOLDER_SIZE_DEBUG")) or \
    os.path.exists(_DEBUG_MARKER)


def _log(message):
    """Trace to stderr.  Must never raise, and never on the caller's account.

    This is called from worker threads, and an exception here would kill the
    worker for good.  stderr is a pipe to the journal; a burst of logging can
    fill it, and if nautilus left it non-blocking the write raises
    BlockingIOError.  Losing a debug line is fine.  Losing a worker is not.
    """
    if not _DEBUG:
        return
    try:
        print("[show-folder-size] %s" % message, file=sys.stderr, flush=True)
    except Exception:
        pass


# --- first-run column visibility --------------------------------------------

NAUTILUS_LIST_SCHEMA = "org.gnome.nautilus.list-view"
VISIBLE_COLUMNS_KEY = "default-visible-columns"
COLUMN_ORDER_KEY = "default-column-order"

# Which view was chosen last, in any window, and what is written under the
# icons in grid view.  See _list_in_view.
NAUTILUS_PREFERENCES_SCHEMA = "org.gnome.nautilus.preferences"
FOLDER_VIEWER_KEY = "default-folder-viewer"
GRID_VIEW = "icon-view"
NAUTILUS_GRID_SCHEMA = "org.gnome.nautilus.icon-view"
CAPTIONS_KEY = "captions"
# References to our column that are not a list view's: Python's, and that of
# the list of all columns Nautilus makes once and keeps.
COLUMN_HOLDERS = 2

_COLUMN_MARKER = os.path.join(
    os.path.expanduser("~"), ".config",
    "show-folder-size-nautilus-column-added")


def _ensure_column_visible():
    """Tick "Total Size" in Visible Columns once, the first time we ever load.

    The packaged gschema override only changes the *default* value of
    `default-visible-columns`.  Ticking any column in the UI writes a dconf
    value, and a dconf value beats a schema default permanently -- so for
    anyone who has ever opened Visible Columns, the override alone is inert.
    This closes that gap from inside the user's own session, which is the only
    place their dconf is writable (a package's postinst runs as root and has
    no business writing into anyone's dconf).

    Done exactly once, recorded by a marker file, so that unticking the column
    afterwards sticks.  A column that silently re-enables itself on every
    restart is one you end up uninstalling the extension to be rid of.
    """
    if os.path.exists(_COLUMN_MARKER):
        return

    try:
        source = Gio.SettingsSchemaSource.get_default()
        if source is None or source.lookup(NAUTILUS_LIST_SCHEMA, True) is None:
            return          # not GNOME Files, or its schemas aren't installed
        settings = Gio.Settings.new(NAUTILUS_LIST_SCHEMA)

        for key in (VISIBLE_COLUMNS_KEY, COLUMN_ORDER_KEY):
            columns = list(settings.get_strv(key))
            if COLUMN_ID not in columns:
                settings.set_strv(key, columns + [COLUMN_ID])
                _log("enabled %s in %s" % (COLUMN_ID, key))
        Gio.Settings.sync()
    except Exception as exc:
        # Leave the marker unwritten so a transient failure retries next load.
        _log("could not enable column automatically: %r" % (exc,))
        return

    try:
        os.makedirs(os.path.dirname(_COLUMN_MARKER), exist_ok=True)
        with open(_COLUMN_MARKER, "w", encoding="utf-8") as handle:
            handle.write(
                "Written by show-folder-size-nautilus %s.\n"
                "\n"
                "Its presence means the Total Size column has already been\n"
                "enabled once, automatically.  It will not be enabled again.\n"
                "Delete this file to have that happen once more; untick the\n"
                "column in Visible Columns to turn it off for good.\n"
                % __version__)
    except OSError as exc:
        _log("could not write column marker: %r" % (exc,))


# --- measurement ------------------------------------------------------------

def format_size(num_bytes):
    """Format like the rest of the desktop does.

    GLib.format_size() is what Nautilus itself calls, so our numbers agree
    with the built-in Size column and follow the user's locale.  It is base-10
    (1024 -> '1.0 kB', 1 GiB -> '1.1 GB').
    """
    return GLib.format_size(num_bytes)


# --- sorting ----------------------------------------------------------------
#
# Clicking the "Total Size" header used to sort the column alphabetically, so
# "9.9 kB" came before "1.2 GB" and the one thing people want this column for
# -- finding the big folders -- did not work.  The README called it unfixable.
# It is not; it just needs the reason it happens.
#
# Nautilus sorts an extension column by comparing the STRINGS the extension
# handed it, with plain strcmp():
#
#     /* it is a normal attribute, compare by strings */
#     result = nautilus_file_compare_for_sort_internal (...);
#     if (result == 0) { ... result = strcmp (value_1, value_2); }
#         -- src/nautilus-file.c, nautilus_file_compare_for_sort_by_attribute_q
#
# and it DISPLAYS the same string, unmodified, in the cell:
#
#     string = nautilus_file_get_string_attribute_q (file, self->attribute_q);
#     gtk_label_set_text (self->label, string);
#         -- src/nautilus-label-cell.c, update_label()
#
# Checked in the Nautilus source for 3.36.3, 42.6, 46.0, 48.0, 50.2 and main:
# it is strcmp in all six, and it is strcmp on the GTK3 tree-view path
# (nautilus-list-model.c) as well as the GTK4 column-view one.  There is no
# sort-key property on NautilusColumn in any of those releases either -- the
# property list is name, attribute, attribute_q, label, description, xalign,
# default-sort-order, visible, and nothing has been added since 3.36.
#
# So sort key and display text are the same string, and the comparison is a
# BYTE comparison rather than a locale collation.  That is the opening: put a
# fixed-width big-endian key in front of the visible text, built out of
# characters that occupy no space when drawn, and byte order becomes numeric
# order while the cell still reads "1.2 GB".
#
# The digits are U+2060 WORD JOINER, U+2061 FUNCTION APPLICATION, U+2062
# INVISIBLE TIMES and U+2063 INVISIBLE SEPARATOR.  They were picked, and then
# measured, against three requirements:
#
#   * Pango draws them as nothing.  All four are Default_Ignorable_Code_Point,
#     which HarfBuzz hides, AND they are in pango_is_zero_width(), which is
#     what Pango's fallback shaper uses when there is no font to shape with --
#     so neither path can turn one into a visible box.  Measured, not assumed:
#     tests/test_sort_key.py lays each one out through PangoCairo and asserts
#     both the logical and the ink extents are unchanged.  That test is how
#     U+034F COMBINING GRAPHEME JOINER and U+FE00 VARIATION SELECTOR-1 were
#     rejected -- both are default-ignorable, and both drew a dotted circle.
#   * They carry no direction and no joining behaviour.  The other zero-width
#     characters Pango knows about are mostly bidi controls (U+202A-202E,
#     U+2066-2069) or joiners (U+200C, U+200D); a bidi control in front of
#     every cell is a good way to reorder somebody's right-to-left file list.
#   * UTF-8 preserves code point order, so U+2060 < U+2061 < U+2062 < U+2063
#     bytewise, which is what makes them usable as ordered digits at all.
#
# Four digits is two bits each, so 32 of them cover the whole unsigned 64-bit
# range exactly -- no clamping, no folder large enough to sort wrongly.  The
# cost is 96 bytes of UTF-8 in front of each value, which is less than the
# path Nautilus is already holding for the same row.  Files used to get an
# empty string and no key; now they get their size and the same kind of key,
# so that files and folders sort together.
#
# If this ever does render wrongly somewhere, `numeric_sort=0` in the config
# turns it off and the column goes back to sorting alphabetically.  That is
# the escape hatch, and it is why the key is built in one function.
SORT_DIGITS = "\u2060\u2061\u2062\u2063"
SORT_KEY_DIGITS = 32                     # 2 bits each: the full uint64 range
SORT_KEY_MAX = (1 << (2 * SORT_KEY_DIGITS)) - 1
NUMERIC_SORT_KEY = "numeric_sort"

# In front of a total that is too low because part of the folder could not be
# read.  It goes after the sort key, which is made from the number alone, so
# it has no say in where the row ends up.
PARTIAL_MARK = "≥ "


def _numeric_sort_enabled():
    """Whether to prefix values with a sort key.  On unless switched off."""
    configured = read_config_value(NUMERIC_SORT_KEY)
    if configured is None:
        return True
    return configured.strip().lower() not in ("0", "no", "off", "false", "")


NUMERIC_SORT = _numeric_sort_enabled()


# The four digits for every possible byte, so that sort_key() looks up eight
# pieces instead of working out 32 digits.  It runs for every cell drawn.
_SORT_KEY_PIECES = tuple(
    "".join(SORT_DIGITS[(byte >> shift) & 3] for shift in (6, 4, 2, 0))
    for byte in range(256))


def sort_key(num_bytes):
    """Fixed-width, invisible, big-endian base-4 encoding of `num_bytes`.

    Fixed width matters as much as the ordering does: strcmp compares
    position by position, so a shorter key would let a small number's key run
    out early and lose to a longer one.  Every key here is exactly
    SORT_KEY_DIGITS long, so digit N of one key is always compared against
    digit N of the other.
    """
    value = int(num_bytes)
    if value < 0:
        value = 0
    elif value > SORT_KEY_MAX:
        value = SORT_KEY_MAX
    return "".join([_SORT_KEY_PIECES[byte] for byte in
                    value.to_bytes(SORT_KEY_DIGITS // 4, "big")])


def cell_value(num_bytes, text=None, partial=False):
    """What to hand Nautilus: the sort key, then what the user reads.

    `text` overrides the rendered half, which is how "Calculating..." gets a
    key too.  A folder still being measured sorts as zero, so descending order
    -- looking for the biggest folders, which is the reason to sort this
    column at all -- fills in from the top as answers arrive instead of
    burying the answers under a screenful of placeholders.

    `partial` puts PARTIAL_MARK in front of the size.
    """
    if text is None:
        text = format_size(num_bytes)
        if partial:
            text = PARTIAL_MARK + text
    if not NUMERIC_SORT:
        return text
    return sort_key(num_bytes) + text


def visible_text(value):
    """The user-visible half of a cell value, with any sort key stripped.

    Only used by the self test and by tests; nothing in the extension needs
    to reverse this, because the byte counts are what is cached, not strings.
    """
    return value.lstrip(SORT_DIGITS)


def _measure_with_gio(path, cancellable, strict=False):
    """Recursive apparent size via GIO -- the call Properties uses.

    Returns bytes, or raises GLib.Error (including on cancellation).
    Releases the GIL for the duration, which keeps Nautilus responsive.

    Anything below `path` that cannot be read is left out without a word.
    With `strict`, the first such thing raises instead.
    """
    flags = Gio.FileMeasureFlags.APPARENT_SIZE
    if strict:
        flags |= Gio.FileMeasureFlags.REPORT_ANY_ERROR
    gfile = Gio.File.new_for_path(path)
    _ok, disk_usage, _dirs, _files = gfile.measure_disk_usage(
        flags,
        cancellable,
        None,          # no progress callback: it would fire on this thread
    )
    return disk_usage


def _measure_with_walk(path):
    """Fallback: sum regular-file sizes with os.walk + os.stat.

    Returns (bytes, partial).  `partial` is True if something was left out
    because it could not be read.  Something that vanished meanwhile does not
    count: it is not part of the folder any more.

    Read-only.  Symlinked directories are not descended into
    (followlinks=False), so no directory tree is counted twice and link loops
    are impossible.  Unreadable entries are skipped rather than aborting.

    This counts what GIO counts, which took measuring rather than assuming.
    Two differences used to make the fallback disagree with the primary about
    the very same folder, so which number you saw depended on whether the GIO
    call happened to fail -- much worse than either number being imperfect:

      * Hard links.  This de-duplicated them by (st_dev, st_ino); GIO does
        not.  One 1 MB file with two names in the tree measures 2 MB.
      * Symlinks.  This skipped them; GIO adds each link's own st_size, which
        is the length of the path it points at.  Small, but it is exactly the
        sort of few-hundred-byte disagreement that looks like a real bug.

    So: every entry that is not a directory contributes its st_size, and a
    symlink to a directory is not a directory.  Follow the host.
    """
    total = 0
    partial = False

    def on_error(error):
        nonlocal partial
        if not isinstance(error, FileNotFoundError):
            partial = True

    # Without onerror, os.walk() keeps a directory it cannot list to itself.
    for dirpath, dirnames, filenames in os.walk(path, topdown=True,
                                                onerror=on_error,
                                                followlinks=False):
        # dirnames carries symlinks-to-directories too, since followlinks
        # only stops the descent -- it does not reclassify the entry.
        for name in dirnames + filenames:
            try:
                info = os.stat(os.path.join(dirpath, name),
                               follow_symlinks=False)
            except OSError as error:
                on_error(error)
                continue

            if not stat.S_ISDIR(info.st_mode):
                total += info.st_size

    return total, partial


def _small_tree(root, limit):
    """Every directory below `root`, or None if there are more than `limit`.

    Stops the moment it finds more than `limit`, so however large the tree,
    this reads at most limit + 1 directories: each one it reads it found
    first, and it stops counting at the limit.

    Symlinks are not followed, for the same reason the measurement does not
    follow them.  A change behind a link does not change this folder's
    total, so watching it would only buy a re-measure that finds nothing.
    Unreadable directories are skipped rather than fatal.
    """
    found = []
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    found.append(entry.path)
                    if len(found) > limit:
                        return None
                    pending.append(entry.path)
        except OSError:
            continue
    return found


def directory_size(path, cancellable=None):
    """(bytes, partial) for `path`, preferring GIO, falling back to os.walk.

    `partial` is True if part of the folder could not be read, False if all
    of it was, and None if that could not be found out.

    A strict measurement that succeeds answers both at once, and for a
    folder that can be read it costs the same as the normal one.  One that
    fails gives no number, so then the normal one has to run as well.

    "Not found" says nothing about what can be read.  It means that something
    was deleted during the scan, which is ordinary in a folder that is being
    used, and usually gone at the next try.  In one that never sits still the
    answer stays None, and _on_result leaves the mark as it was.
    """
    partial = None
    for _attempt in range(1 + STRICT_RETRIES):
        try:
            return _measure_with_gio(path, cancellable, strict=True), False
        except GLib.Error as error:
            if cancellable is not None and cancellable.is_cancelled():
                raise
            if not error.matches(Gio.io_error_quark(),
                                 Gio.IOErrorEnum.NOT_FOUND):
                _log("cannot read all of %s (%s)" % (path, error.message))
                partial = True
                break

    try:
        return _measure_with_gio(path, cancellable), partial
    except GLib.Error as error:
        if cancellable is not None and cancellable.is_cancelled():
            raise
        _log("gio measure failed for %s (%s); falling back to os.walk"
             % (path, error.message))
        return _measure_with_walk(path)


# --- persistent cache -------------------------------------------------------
#
# On-disk shape:
#   {"format": 2, "entries": {"<path>": [<mtime_ns>, <bytes>], ...}}
# Byte counts, not formatted text -- see the header.  A negative byte count
# means "this failed to measure"; it is kept so a permission-denied folder
# is not retried on every single redraw.
#
# A folder that could not be read completely has a third item, which is always
# true: [<mtime_ns>, <bytes>, true].  In memory the entries are tuples of the
# same shape, so len(entry) > 2 is the mark.  All others keep two items, so
# their files look the way they always did and CACHE_FORMAT did not have to
# change, which would have thrown everyone's cache away.  Versions up to 1.2.0
# skip a row with three items and measure that folder again.


def _read_raw_cache(path):
    """(format, raw rows) of a cache file, or (None, {}) if it is not one."""
    if not path:
        return None, {}

    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return None, {}

    if not isinstance(raw, dict) or "format" not in raw:
        return None, {}
    return raw.get("format"), raw.get("entries") or {}


def _add_rows(entries, rows):
    """Convert raw JSON rows and put them into `entries`."""
    for key, value in rows.items():
        # Nearly every row this project writes is a list of two ints, and
        # there can be a million of them, so those skip the conversions below.
        # Exact types, because True is an int as far as isinstance() is
        # concerned.
        if type(value) is list and len(value) == 2:
            mtime_ns, num_bytes = value
            if type(mtime_ns) is int and type(num_bytes) is int:
                entries[key] = (mtime_ns, num_bytes)
                continue
        try:
            if type(value) is list and len(value) == 3 and value[2] is True:
                entries[str(key)] = (int(value[0]), int(value[1]), True)
                continue
            mtime_ns, num_bytes = value
            entries[str(key)] = (int(mtime_ns), int(num_bytes))
        except (TypeError, ValueError):
            continue          # skip the bad row, keep the good ones


def read_cache_file(path):
    """(format, entries) for a cache file, whatever version wrote it.

    Returns (None, empty) if it is missing, unreadable, or not a cache at all.

    Deliberately does NOT insist on the current CACHE_FORMAT, which is the
    difference between this and load_cache(): reading a file written by an
    older version is the entire point of the upgrade path, and a loader that
    refuses to look at one cannot offer to import it.
    """
    version, rows = _read_raw_cache(path)
    entries = OrderedDict()
    _add_rows(entries, rows)
    return version, entries


def read_cache_any(path):
    """(format, entries) from a cache file, or from a directory of shards.

    Lets the upgrade path take whatever the user points at without them
    having to know that this version keeps a hundred files where older ones
    kept a single sizes.json.
    """
    if not path or not os.path.isdir(path):
        return read_cache_file(path)

    merged = OrderedDict()
    version = None
    names = ["sizes.json"] + [SHARD_TEMPLATE % i for i in range(SHARD_COUNT)]
    for name in names:
        found_version, found = read_cache_file(os.path.join(path, name))
        if found_version is None:
            continue
        if version is None:
            version = found_version
        merged.update(found)
    return version, merged


def load_cache():
    """Merge every shard.  Any problem returns an empty cache, never raises.

    A corrupt or unreadable cache is not worth a broken file manager: the
    worst case of ignoring it is that sizes get measured again.  That applies
    per shard, so one damaged file costs a hundredth of the cache rather than
    all of it, which is a quiet second benefit of splitting it up.

    The pre-shard single file is read first, so that a sharded value wins over
    a stale copy of the same path still sitting in it.

    One thing sharding costs, recorded rather than discovered later: entries
    come back grouped by shard, not in the order they were last used, so the
    LRU order that CACHE_LIMIT evicts by is arbitrary after a restart.  It is
    a small loss -- eviction at a limit of a million entries is rare, and the
    indexer caps by size rather than recency anyway -- and the alternative is
    storing a sequence number on every entry to rebuild an order that is only
    consulted when the cache is full.
    """
    if not CACHE_DIR:
        return OrderedDict()

    entries = OrderedDict()
    files = 0
    for candidate in [CACHE_PATH] + [shard_path(i) for i in range(SHARD_COUNT)]:
        version, rows = _read_raw_cache(candidate)
        if version is None:
            continue
        if version != CACHE_FORMAT:
            # Not a warning: an old file sitting there is the normal state
            # right after an upgrade, and the setup window offers to import it.
            _log("%s is format %r, this version wants %d; ignoring it"
                 % (candidate, version, CACHE_FORMAT))
            continue
        _add_rows(entries, rows)
        files += 1

    if files:
        _log("loaded %d cached sizes from %d file(s) in %s"
             % (len(entries), files, CACHE_DIR))
    return entries


def find_existing_caches():
    """Every size cache on this machine we can find, for the upgrade flow.

    Returns [(path, format, entry_count, mtime_epoch)], newest file first,
    with the cache this version would use excluded -- it is not something to
    offer to import into itself.

    Looks in four places, because "where is the old cache" has four answers
    and getting it wrong means telling someone their hours of indexing are
    gone when the file is right there:

      * the XDG default for this name
      * the XDG default for the pre-0.5.0 name, nautilus-total-size
      * cache_dir= in this version's config files
      * cache_dir= in the pre-0.5.0 config files, for anyone who moved it

    Read-only, and a location that does not exist simply does not appear.
    """
    xdg = os.environ.get("XDG_CACHE_HOME") or \
        os.path.join(os.path.expanduser("~"), ".cache")

    candidates = [
        os.path.join(xdg, "show-folder-size-nautilus"),
        os.path.join(xdg, LEGACY_CACHE_NAME),
    ]
    for files in (CONFIG_FILES, LEGACY_CONFIG_FILES):
        configured = read_config_value("cache_dir", files=files)
        if configured:
            candidates.append(os.path.expanduser(configured))

    ours = os.path.abspath(CACHE_DIR) if CACHE_DIR else None

    found = []
    seen = set()
    for directory in candidates:
        directory = os.path.abspath(directory)
        if directory in seen or directory == ours:
            continue
        seen.add(directory)

        # The whole directory, not just sizes.json: older versions kept one
        # file, this one keeps a hundred, and someone importing should not
        # have to know which layout they are pointing at.
        version, entries = read_cache_any(directory)
        if version is None or not entries:
            continue

        modified = 0.0
        try:
            for name in os.listdir(directory):
                if name.startswith("sizes") and name.endswith(".json"):
                    modified = max(
                        modified,
                        os.stat(os.path.join(directory, name)).st_mtime)
        except OSError:
            pass
        found.append((directory, version, len(entries), modified))

    found.sort(key=lambda row: row[3], reverse=True)
    return found


# How many rows are turned into JSON at a time.  json.dumps() is C code that
# holds the GIL until it returns, and this runs on a thread inside nautilus,
# where that means a frozen window: 4ms for the 10,000 rows of a full cache's
# shard, 44ms for a lopsided one of 100,000.  This many take under 1ms.
JSON_CHUNK_ROWS = 2000


def _json_pieces(payload):
    """Yield json.dumps(payload) in pieces, a long "entries" split by rows.

    Joined up, the pieces are exactly what one json.dumps() call returns.
    """
    rows = payload.get("entries") if isinstance(payload, dict) else None
    # Splitting relies on the rows being the last thing in the payload.
    if (not isinstance(rows, dict) or len(rows) <= JSON_CHUNK_ROWS or
            list(payload)[-1] != "entries"):
        yield json.dumps(payload)
        return

    # '{"format": 2, "entries": {}}' without its last two braces.
    yield json.dumps({**payload, "entries": {}})[:-2]
    separator = ""
    chunk = {}
    for key, value in rows.items():
        chunk[key] = value
        if len(chunk) == JSON_CHUNK_ROWS:
            yield separator + json.dumps(chunk)[1:-1]
            separator = ", "
            chunk = {}
    if chunk:
        yield separator + json.dumps(chunk)[1:-1]
    yield "}}"


def _write_json_atomic(path, payload):
    """Write one JSON file atomically.  Never raises; returns success.

    Atomic because the alternative is a truncated JSON file if nautilus dies
    mid-write, which would silently poison every future start: write a
    temporary file in the same directory, then os.replace() onto the target.
    """
    handle = None
    temp_path = None
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(dir=CACHE_DIR, prefix=".sizes-",
                                         suffix=".tmp")
        # os.fdopen() takes ownership of the descriptor only if it succeeds.
        # If it raises (ENOMEM, a bad encoding) the fd is still open and
        # nothing below will ever close it, so a repeatedly failing save
        # would exhaust the process' descriptors -- inside nautilus, taking
        # the file manager down with it.
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        # Not json.dump(): that one always uses the pure Python encoder, which
        # takes nearly three times as long as the C one behind json.dumps().
        for piece in _json_pieces(payload):
            handle.write(piece)           # lets go of the GIL while it writes
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        os.replace(temp_path, path)
        temp_path = None
        return True
    except Exception as exc:
        _log("could not write %s: %r" % (path, exc))
        return False
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass
        if temp_path is not None:
            try:
                os.unlink(temp_path)      # only ever our own temp file
            except OSError:
                pass


# Parent directories whose shard save_cache() remembers while it runs.  Bounded
# because a cache at CACHE_LIMIT can have hundreds of thousands of them.
SHARD_MEMO_LIMIT = 65536


def save_cache(entries, shards=None):
    """Write the cache.  Never raises.

    `shards` limits the write to those shard numbers, which is the point of
    sharding: the extension knows which shards its new measurements landed in
    and rewrites only those, turning a 158 MB write into a 1.6 MB one.  Pass
    None to write everything, which is what a full re-index wants.
    """
    if not CACHE_DIR:
        return False

    # Accepts a mapping or an already-flattened sequence of (path, entry)
    # pairs, an entry being (mtime, bytes) or (mtime, bytes, True).  The
    # extension passes the latter, snapshotted on a worker thread; the indexer
    # and the setup window pass dicts.
    pairs = entries.items() if hasattr(entries, "items") else entries
    wanted = None if shards is None else set(shards)

    # Every entry has to be looked at even when one shard is wanted, so this
    # loop is most of the work of a small save.  Siblings share a shard, so it
    # is worked out once per parent: the text up to and including the last
    # slash, which is all that os.path.dirname() goes by.
    buckets = {}
    known = {}
    for path, value in pairs:
        parent = path[:path.rfind("/") + 1]
        index = known.get(parent)
        if index is None:
            if parent:
                # What dirname() does: drop the trailing slashes, unless
                # there is nothing else.
                index = _shard_of_parent(parent.rstrip("/") or parent)
                if len(known) >= SHARD_MEMO_LIMIT:
                    known.clear()
                known[parent] = index
            else:
                index = shard_for(path)   # no slash: keyed on the whole name
        if wanted is not None and index not in wanted:
            continue
        # A tuple is written exactly like a list, so the usual case needs no
        # copy.
        buckets.setdefault(index, {})[path] = \
            value if type(value) is tuple else list(value)

    succeeded = True
    written = 0
    for index in (range(SHARD_COUNT) if wanted is None else sorted(wanted)):
        target = shard_path(index)
        bucket = buckets.get(index)

        if not bucket:
            # Everything that lived here is gone: evicted by CACHE_LIMIT, or
            # the directories were deleted.  The file has to go too, or the
            # next load merges those entries straight back in and they become
            # immortal.  Only ever one of our own shard files.
            if os.path.exists(target):
                try:
                    os.unlink(target)
                except OSError as exc:
                    _log("could not remove empty shard %s: %r" % (target, exc))
            continue

        if _write_json_atomic(target,
                              {"format": CACHE_FORMAT, "entries": bucket}):
            written += 1
        else:
            succeeded = False

    # Once the shards hold everything, the pre-shard file is a stale duplicate
    # that load_cache would otherwise keep merging in for ever.  Only removed
    # after a complete, successful write, and it is our own file in our own
    # cache directory.
    if succeeded and wanted is None and CACHE_PATH and os.path.exists(CACHE_PATH):
        try:
            os.unlink(CACHE_PATH)
            _log("migrated to shards; removed %s" % CACHE_PATH)
        except OSError as exc:
            _log("could not remove %s: %r" % (CACHE_PATH, exc))

    _log("saved %d entries across %d shard(s)"
         % (sum(len(b) for b in buckets.values()), written))
    return succeeded


# --- the extension ----------------------------------------------------------

def _tracker_socket():
    """Where the tracker listens, or "" if it is not to be used."""
    path = os.environ.get(TRACKER_ENV_VAR)
    if path is not None:
        return path
    if (read_config_value(TRACKER_KEY) or "1").strip().lower() in (
            "0", "no", "off", "false"):
        return ""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return os.path.join(runtime, "show-folder-size.sock") if runtime else ""


class _Tracker:
    """A connection to the tracker, for the main thread only.

    Never waits for it.  What it says arrives as on_said(path, dict), and
    on_lost() is called when it is gone.  Its protocol is in tracker/README.md.
    """

    def __init__(self, on_said, on_lost):
        self._on_said, self._on_lost = on_said, on_lost
        self._path = _tracker_socket()
        self._socket = None
        self._sources = {}              # GLib's number for reading, writing
        self._received, self._to_send = b"", b""
        self._next_try = 0.0

    def ready(self):
        """Is it there?  Looks for it now and then if it was not."""
        if self._socket is not None:
            return True
        now = time.monotonic()
        if not self._path or now < self._next_try:
            return False
        self._next_try = now + TRACKER_RETRY_S
        link = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        link.setblocking(False)
        try:
            link.connect(self._path)
        except OSError:                 # also if it has no time for us
            link.close()
            return False
        self._socket = link
        self._sources["in"] = GLib.io_add_watch(
            link.fileno(), GLib.PRIORITY_DEFAULT,
            GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
            self._on_readable)
        _log("the tracker is there")
        return True

    def ask(self, what, path):
        if self._socket is not None:
            self._to_send += json.dumps(
                {"ask": what, "path": path}).encode("ascii") + b"\n"
            self._send()

    def _send(self, *_args):
        try:
            while self._to_send and self._socket is not None:
                sent = self._socket.send(self._to_send)
                self._to_send = self._to_send[sent:]
        except (BlockingIOError, InterruptedError):
            if "out" not in self._sources:
                self._sources["out"] = GLib.io_add_watch(
                    self._socket.fileno(), GLib.PRIORITY_DEFAULT,
                    GLib.IOCondition.OUT, self._send)
            return GLib.SOURCE_CONTINUE
        except OSError:
            self.close()
            GLib.idle_add(self._lost, priority=GLib.PRIORITY_DEFAULT)
        self._sources.pop("out", None)
        return GLib.SOURCE_REMOVE

    def _lost(self):
        self._on_lost()
        return GLib.SOURCE_REMOVE

    def _on_readable(self, _fd, _condition):
        try:
            data = self._socket.recv(262144)
        except (BlockingIOError, InterruptedError):
            return GLib.SOURCE_CONTINUE
        except OSError:
            data = b""
        if not data:
            self._sources.pop("in", None)       # returning False removes it
            self.close()
            self._on_lost()
            return GLib.SOURCE_REMOVE
        lines = (self._received + data).split(b"\n")
        self._received = lines.pop()
        for line in lines:
            try:
                said = json.loads(line)
                path = said.get("path")
                if said.get("watching") and path:
                    self._on_said(path, said)
            except Exception as exc:
                _log("cannot make sense of the tracker: %r" % (exc,))
            if self._socket is None:
                return GLib.SOURCE_REMOVE       # closed in there
        return GLib.SOURCE_CONTINUE

    def close(self):
        for source in self._sources.values():
            GLib.source_remove(source)
        self._sources.clear()
        if self._socket is not None:
            self._socket.close()
        self._socket = None
        self._received = self._to_send = b""


class ShowFolderSizeColumn(GObject.GObject,
                      Nautilus.ColumnProvider,
                      Nautilus.InfoProvider):
    """Registers the column and fills it in, lazily and off the main thread."""

    def __init__(self):
        super().__init__()
        # Everything below is touched only from the GTK main thread except
        # _work_queue, which is the thread-safe handoff to the workers.
        # Loaded on a worker, not here.  This runs while nautilus is starting,
        # and at CACHE_LIMIT the read is 1.1s of json.load plus 0.8s of
        # rebuilding the dict -- two seconds of a file manager not appearing,
        # which its user would rightly blame on whatever they installed last.
        # Until it arrives every lookup simply misses, which costs a
        # measurement that was going to happen anyway on a cold cache.
        self._cache = OrderedDict()   # path -> (mtime_ns, bytes[, True])
        self._cache_loaded = False
        self._jobs = {}               # path -> [FileInfo, ...]
        self._queued_at = {}          # path -> monotonic seconds
        self._requeues = {}           # path -> times the watchdog re-queued it
        self._awaiting_reread = set()  # paths nudged but not yet re-asked for
        # The way back from the workers, so these two are touched from every
        # thread: (callback, args) for the main thread to run, and whether a
        # _drain is on its way to do so.  See _hand_over.
        self._inbox = deque()
        self._drain_due = False
        self._pump_fast_id = None
        self._pump_fast_quiet = 0       # its ticks since anything finished
        self._monitors = OrderedDict()  # path -> Gio.FileMonitor (LRU)
        # Folders currently shown as rows, so that a change underneath one
        # can be pushed back into its cell -- see _on_fs_change for why that
        # is not something Nautilus does by itself.
        self._rows = OrderedDict()      # path -> Nautilus.FileInfo (LRU)
        self._cost = {}                 # path -> seconds its last measure took
        # path -> monotonic time of its last measurement in THIS session.
        # Deliberately not saved: a fresh session re-checks what it shows.
        self._verified = OrderedDict()
        self._refresh_due = set()       # rows to re-measure at the next tick
        self._refresh_id = None
        self._deep = OrderedDict()      # path -> Gio.FileMonitor (LRU)
        # In both _monitors and _deep, None stands for a watch that has been
        # asked for but not created yet -- see _create_watches.
        self._watch_id = None           # timer that creates them
        self._watch_since = 0           # wall clock ns when it was started
        self._watch_free = WATCHES_AT_ONCE   # may still be created right away
        self._refresh_at = 0.0          # monotonic time _refresh_id is due
        self._scanned = set()           # rows whose trees have been listed
        self._scans_pending = 0         # scan jobs not yet back on this thread
        self._saves_pending = 0         # save threads not yet back
        self._pump_id = None
        self._watchdog_id = None
        self._save_id = None
        self._dirty = False
        # Which shards have changed since the last write.  Rewriting only
        # these is the entire reason the cache is split into files.
        self._dirty_shards = set()
        self._work_queue = queue.SimpleQueue()
        self._workers = []
        # Whether a window may be showing a list -- see _list_in_view.
        self._listed = True
        self._only_grid_chosen = False  # what the settings say about it
        self._view_settings = ()        # kept, or their signals stop
        self._view_id = None            # timer after one of them changed
        self._column = None             # only if its holders are counted
        self._unseen = OrderedDict()    # path -> weak reference to a FileInfo
        self._unseen_prune_at = UNSEEN_PRUNE_AT
        self._ask_id = None             # running while _unseen is asked about
        self._epoch = 0                 # goes up whenever everything stops
        # What the tracker knows.  By the path of the row, which may lead
        # through a link; the tracker knows the real one only.
        self._live = {}                 # path -> (bytes, partial, left out)
        self._asked = {}                # path -> when to stop waiting for it
        self._refused = set()           # it does not know these
        self._names = {}                # real path -> {paths of rows}
        self._reals = {}                # and the other way round
        self._left = {}                 # what it leaves out: path ->
                                        # (bytes, partial, when, seconds)
        self._left_pending = set()
        self._asked_id = None           # timer for _asked
        self._remote_id = None          # timer for folders on other computers
        self._real_dir = ("", "", 0.0)  # the last one: path, real path, when
        self._remote_mounts = ((), 0.0)
        self._tracker = _Tracker(self._on_tracked, self._on_tracker_lost)
        _ensure_column_visible()
        self._follow_view()
        self._follow_ejecting()
        threading.Thread(target=self._load_cache_worker,
                         name="show-folder-size-load", daemon=True).start()
        self._pump_start()

    def _load_cache_worker(self):
        """Read the cache off the main thread, then hand it over."""
        try:
            entries = load_cache()
        except Exception as exc:              # never take nautilus down
            _log("cache load failed: %r" % (exc,))
            entries = OrderedDict()
        GLib.idle_add(self._on_cache_loaded, entries,
                      priority=GLib.PRIORITY_DEFAULT)

    def _on_cache_loaded(self, entries):
        """Main thread: merge the file under whatever was measured meanwhile.

        `entries.update(self._cache)` and not the other way round: anything
        measured while the file was being read is newer than the file, and
        letting the file win would throw away fresh results and, worse,
        resurrect stale sizes for directories that had just been re-measured.
        """
        entries.update(self._cache)
        self._cache = entries
        while len(self._cache) > CACHE_LIMIT:
            evicted, _value = self._cache.popitem(last=False)
            self._dirty_shards.add(shard_for(evicted))
        self._cache_loaded = True
        _log("cache ready: %d entries" % len(self._cache))

        # A save deferred because the cache had not loaded yet still needs to
        # happen; without this a measurement made during the load would sit
        # unsaved until the next unrelated change.
        if self._dirty:
            self._schedule_save()
        return GLib.SOURCE_REMOVE

    # -- Nautilus.ColumnProvider --------------------------------------------

    def get_columns(self):
        _log("registered column on libnautilus-extension %s" % NAUTILUS_ABI)
        # Always the same one where its holders are counted: see _list_in_view.
        return (self._new_column() if self._column is None
                else self._column,)

    @staticmethod
    def _new_column():
        column = Nautilus.Column(
            name=COLUMN_ID,
            attribute=ATTRIBUTE,
            label=COLUMN_LABEL,
            description="Size of a file, or of everything in a folder",
        )
        try:
            # Right-align sizes where the Nautilus build supports it.
            column.set_property("xalign", 1.0)
        except (TypeError, ValueError):
            pass
        return column

    # -- Nautilus.InfoProvider ----------------------------------------------

    def update_file_info_full(self, provider, handle, closure, file_info):
        """Entry point used by libnautilus-extension 4.0.

        Always COMPLETE, never IN_PROGRESS -- see the header for why.
        """
        self._fill_in(file_info)
        return Nautilus.OperationResult.COMPLETE

    def update_file_info(self, file_info):
        """Legacy one-argument entry point.  Identical behaviour."""
        self._fill_in(file_info)

    def cancel_update(self, provider, handle):
        """Nothing to cancel: this provider never reports IN_PROGRESS."""

    def _fill_in(self, file_info):
        try:
            listed = self._list_in_view()
            text, path, mtime_ns = self._resolve(file_info)
        except Exception as exc:                      # never break the view
            _log("update failed: %r" % (exc,))
            file_info.add_string_attribute(ATTRIBUTE, "")
            return

        file_info.add_string_attribute(ATTRIBUTE, text)
        if path is not None and listed:
            self._enqueue(path, mtime_ns, file_info)

    # -- value resolution ----------------------------------------------------

    def _resolve(self, file_info):
        """Return (text, path, mtime_ns).

        `path` is None when the text is final; otherwise it names the folder
        the caller should queue a measurement for.
        """
        if file_info.get_uri_scheme() != "file":
            return "", None, 0

        location = file_info.get_location()
        path = location.get_path() if location is not None else None
        if not path:
            return "", None, 0

        # Watch the folder being VIEWED, not only the folders shown in it.
        # Without this, deleting files in a folder opened from the sidebar, a
        # bookmark or a search changed nothing above it: its parent's total
        # is keyed by the parent's mtime, which a deletion one level further
        # down does not move.  With it, the change marks every ancestor
        # stale, and each is re-measured when next shown.
        self._watch(os.path.dirname(path))

        try:
            info = os.lstat(path)
        except OSError:
            return "", None, 0

        # A file's own size, so that files and folders sort together.  These
        # used to be blank, to not repeat Nautilus' Size column.  The size is
        # in the lstat above, so there is nothing to measure, cache or watch.
        # Nautilus asks again by itself once whatever writes to the file has
        # closed it, which is also when its own Size column changes.
        if stat.S_ISREG(info.st_mode):
            return cell_value(info.st_size), None, 0

        # What is left is folders, and links, devices, sockets and pipes.
        # Those have no size worth sorting by, and stay blank.
        if not stat.S_ISDIR(info.st_mode):
            return "", None, 0

        mtime_ns = info.st_mtime_ns
        self._remember_row(path, file_info)
        cached = self._cache.get(path)
        if self._ask_tracker(path):
            # It knows the total, or will say so in a moment; until then, show
            # what there is.  No measuring and no watches: it has them.
            self._awaiting_reread.discard(path)
            total = self._live_total(path)
            if total is not None:
                return cell_value(total[0], partial=total[1]), None, 0
            if cached is not None and cached[1] >= 0:
                return cell_value(cached[1], partial=len(cached) > 2), None, 0
            return cell_value(0, PENDING_TEXT), None, 0
        if cached is not None and cached[0] == mtime_ns:
            self._cache.move_to_end(path)
            # Nautilus came back for this value, so the nudging worked and
            # any pending retry can stop.
            self._awaiting_reread.discard(path)
            self._watch(path)
            self._scan_tree(path)
            text = cell_value(cached[1], partial=len(cached) > 2) \
                if cached[1] >= 0 else ""
            # Show it now, and if it has not been checked lately, check it.
            # See REVALIDATE_MIN_S for why the mtime alone is not enough.
            if self._due_for_check(path):
                return text, path, mtime_ns
            return text, None, 0

        # Out of date.  If there is an older total, keep showing it while the
        # new one is measured, rather than flipping to "Calculating...".  The
        # placeholder sorts as zero, so in a view sorted by this column every
        # update used to send the row to the far end and back again -- and a
        # number that is a few seconds old is more use to look at than no
        # number at all.  Only a folder never measured says "Calculating...".
        if cached is not None and cached[1] >= 0:
            return (cell_value(cached[1], partial=len(cached) > 2), path,
                    mtime_ns)
        return cell_value(0, PENDING_TEXT), path, mtime_ns

    def _due_for_check(self, path):
        """True if a cached total should be re-measured before it is trusted.

        Never checked in this session: yes, whatever the cache says.  Checked
        before: once REVALIDATE_MIN_S has passed, or REFRESH_COST_FACTOR times
        its last measurement for a folder slow to measure.  A re-ask that only
        answers our own nudge lands inside that window and costs nothing.
        """
        checked = self._verified.get(path)
        if checked is None:
            return True
        interval = max(REVALIDATE_MIN_S,
                       self._cost.get(path, 0.0) * REFRESH_COST_FACTOR)
        return time.monotonic() - checked > interval

    def _remember_row(self, path, file_info):
        """Hold on to the FileInfo for a folder shown as a row, LRU-bounded.

        Holding it is what lets a filesystem change reach the cell: without
        one, the only way to get Nautilus to call us again is for it to
        decide on its own that the folder changed, and for a change inside
        the folder it never does.
        """
        if not self._listed:
            self._remember_unseen(path, file_info)
            return
        self._rows[path] = file_info
        self._rows.move_to_end(path)
        limit = TRACKED_LIMIT if self._live else MONITOR_LIMIT
        while len(self._rows) > limit:
            old_path, _info = self._rows.popitem(last=False)
            self._cost.pop(old_path, None)
            self._scanned.discard(old_path)
            self._forget_tracked(old_path)

    # -- what the tracker knows ----------------------------------------------

    @staticmethod
    def _is_shown(file_info):
        """Does anybody but us still hold on to this row?

        Nautilus lets go of its files when a window moves on, and does not
        say so.  Ours is the last reference then.
        """
        return getattr(file_info, "__grefcount__", 2) > 1

    def _real_path(self, path):
        """The path without links, as the tracker knows it.

        The row itself is a folder and no link; what leads there may be one.
        Rows come folder by folder, so remembering one of them will do.
        """
        above, name = os.path.split(path)
        now = time.monotonic()
        if self._real_dir[0] != above or now - self._real_dir[2] > 2:
            self._real_dir = (above, os.path.realpath(above), now)
        return os.path.join(self._real_dir[1], name)

    def _ask_tracker(self, path):
        """True if the total of this row comes from the tracker."""
        if path in self._live or path in self._asked:
            return True
        if not self._listed or not self._tracker.ready():
            self._refused.discard(path)
            return False
        if path in self._refused:
            return False                    # it will say if that changes
        real = self._real_path(path)
        self._names.setdefault(real, set()).add(path)
        self._reals[path] = real
        self._wait_for_tracker(path, TRACKER_WAIT_S)
        self._tracker.ask("watch", real)
        return path in self._asked          # sending may have failed

    def _wait_for_tracker(self, path, seconds):
        self._asked[path] = time.monotonic() + seconds
        if self._asked_id is None:
            self._asked_id = GLib.timeout_add(200, self._on_waited)

    def _on_waited(self):
        """Timer: measure what the tracker has not answered in time."""
        now = time.monotonic()
        for path in [p for p, until in self._asked.items() if until < now]:
            del self._asked[path]
            self._refused.add(path)         # but it may still say something
            self._measure_instead(path)
        if self._asked:
            return GLib.SOURCE_CONTINUE
        self._asked_id = None
        return GLib.SOURCE_REMOVE

    def _forget_tracked(self, path):
        """This row is of no interest any more."""
        self._live.pop(path, None)
        self._asked.pop(path, None)
        self._refused.discard(path)
        real = self._reals.pop(path, None)
        paths = self._names.get(real)
        if paths is not None:
            paths.discard(path)
            if not paths:
                del self._names[real]
                self._tracker.ask("forget", real)

    def _on_tracked(self, real, said):
        """The tracker says something about a folder."""
        status = said.get("status")
        for path in list(self._names.get(real, ())):
            file_info = self._rows.get(path)
            if file_info is None or not self._is_shown(file_info):
                self._rows.pop(path, None)
                self._forget_tracked(path)
                continue
            if status == "live" and real not in said["other disks"]:
                self._asked.pop(path, None)
                self._refused.discard(path)
                self._live[path] = (said["bytes"], bool(said["partial"]),
                                    tuple(said["other disks"]))
                self._show_live(path)
            elif status == "scanning" and path in self._live:
                # It was known until now, so it soon will be again.
                del self._live[path]
                self._wait_for_tracker(path, TRACKER_RESCAN_S)
            else:
                waiting = path in self._live or path in self._asked
                self._live.pop(path, None)
                self._asked.pop(path, None)
                self._refused.add(path)
                if waiting:
                    self._measure_instead(path)

    def _on_tracker_lost(self):
        """It ended.  Everything as if it had never been there."""
        _log("the tracker is gone")
        rows = list(self._live) + list(self._asked)
        self._drop_tracker()
        for path in rows:
            self._measure_instead(path)

    def _drop_tracker(self):
        self._tracker.close()
        for state in (self._live, self._asked, self._refused, self._names,
                      self._reals):
            state.clear()

    def _measure_instead(self, path):
        """What _resolve would have done, had there been no tracker."""
        file_info = self._rows.get(path)
        if file_info is None or not self._is_shown(file_info) \
                or not self._list_in_view():
            return
        try:
            mtime_ns = os.lstat(path).st_mtime_ns
        except OSError:
            return
        self._watch(path)
        self._enqueue(path, mtime_ns, file_info)

    def _live_total(self, path):
        """(bytes, partial), or None as long as a part of it is not known."""
        live = self._live.get(path)
        if live is None:
            return None
        num_bytes, partial, left = live
        for other in left:
            known = self._left.get(other)
            if known is None or time.monotonic() - known[2] > max(
                    REMOTE_CHECK_S, known[3] * REMOTE_COST_FACTOR):
                self._measure_left(other)
            if known is None:
                num_bytes = None
            elif num_bytes is not None:
                num_bytes += known[0]
                partial = partial or known[1]
        if left:
            self._start_remote_timer()
        return None if num_bytes is None else (num_bytes, partial)

    def _measure_left(self, path):
        """Something that the tracker does not follow, inside what it does."""
        if path not in self._left_pending:
            self._left_pending.add(path)
            self._start_workers()
            self._work_queue.put(("left", path, self._epoch))

    def _on_left(self, path, num_bytes, partial, seconds, epoch):
        self._left_pending.discard(path)
        if epoch != self._epoch:
            return
        if num_bytes < 0:
            num_bytes, partial = 0, True
        if partial is None:
            partial = self._left.get(path, (0, False))[1]
        self._left[path] = (num_bytes, partial, time.monotonic(), seconds)
        for row, live in list(self._live.items()):
            if path in live[2]:
                self._show_live(row)

    def _show_live(self, path):
        """Main thread: put the tracker's number in the cell, and keep it."""
        file_info = self._rows.get(path)
        total = self._live_total(path)
        if file_info is None or total is None:
            return
        text = cell_value(total[0], partial=total[1])
        try:
            mtime_ns = os.lstat(path).st_mtime_ns
        except OSError:
            return                          # gone; that is said separately
        entry = (mtime_ns, total[0], True) if total[1] \
            else (mtime_ns, total[0])
        if self._cache.get(path) != entry:
            self._cache[path] = entry       # for the next start of Nautilus
            self._cache.move_to_end(path)
            self._dirty_shards.add(shard_for(path))
            self._schedule_save()
        if not self._write_cell(file_info, text) \
                and path not in self._awaiting_reread:
            self._awaiting_reread.add(path)
            self._nudge(path, [file_info], 1)

    def _follow_ejecting(self):
        """Have the tracker let go of a drive that is about to be unmounted.

        Only while it reads a new drive is anything open there, but that is
        just when somebody notices that it was the wrong one.
        """
        try:
            self._volumes = Gio.VolumeMonitor.get()
            self._volumes.connect("mount-pre-unmount", self._on_ejecting)
        except Exception as exc:
            _log("cannot tell when a drive is ejected: %r" % (exc,))

    def _on_ejecting(self, _monitor, mount):
        path = mount.get_root().get_path()
        if path and self._tracker.ready():
            self._tracker.ask("release", path)

    # -- folders on other computers ------------------------------------------

    def _is_remote(self, path):
        """Is this on another computer, as far as /proc/self/mounts says?"""
        places, when = self._remote_mounts
        now = time.monotonic()
        if now - when > TRACKER_RETRY_S or not when:
            places = []
            try:
                with open("/proc/self/mounts", encoding="utf-8",
                          errors="surrogateescape") as source:
                    for line in source:
                        fields = line.split(" ")
                        kind = fields[2]
                        if kind in REMOTE_FILESYSTEMS or kind.startswith(
                                "fuse."):
                            place = fields[1]
                            for code, meant in (("\\040", " "), ("\\011", "\t"),
                                                ("\\012", "\n"), ("\\134", "\\")):
                                place = place.replace(code, meant)
                            places.append(place.rstrip("/") + "/")
            except (OSError, IndexError):
                pass
            places = tuple(places)
            self._remote_mounts = (places, now)
        return bool(places) and (path + "/").startswith(places)

    def _start_remote_timer(self):
        if self._remote_id is None:
            self._remote_id = GLib.timeout_add_seconds(
                max(1, REMOTE_CHECK_S // 2), self._remote_tick)

    def _remote_tick(self):
        """Timer: measure again what may have changed without a word.

        Only what is on screen, and no more than a REMOTE_COST_FACTORth of the
        time: a folder that takes a minute is looked at every twenty.
        """
        going_on = False
        if self._list_in_view():
            now = time.monotonic()
            for path, file_info in list(self._rows.items()):
                live = self._live.get(path)
                if live is not None:
                    if live[2] and self._is_shown(file_info):
                        going_on = True
                        self._live_total(path)      # asks for what is old
                elif path not in self._asked and self._is_remote(path) \
                        and self._is_shown(file_info):
                    going_on = True
                    checked = self._verified.get(path)
                    if checked is not None and now - checked > max(
                            REMOTE_CHECK_S - 1, REMOTE_COST_FACTOR
                            * self._cost.get(path, 0.0)):
                        self._schedule_refresh([path])
        if going_on:
            return GLib.SOURCE_CONTINUE
        self._remote_id = None
        return GLib.SOURCE_REMOVE

    # -- is there a list to fill in? -----------------------------------------

    def _follow_view(self):
        """Arrange for _list_in_view to be able to say no.

        Until this has succeeded it says yes, which is how it always was.
        Taking a list for a grid would leave its sizes missing for good, the
        other way round only costs the work that used to be done anyway.  So
        ABI 3.0, where none of this was tried, stays as it was.
        """
        if NAUTILUS_ABI == "3.0":
            return
        try:
            # Looked up first: Gio.Settings aborts the whole process for a
            # schema or a key that is not there.
            source = Gio.SettingsSchemaSource.get_default()
            wanted = ((NAUTILUS_PREFERENCES_SCHEMA, FOLDER_VIEWER_KEY),
                      (NAUTILUS_GRID_SCHEMA, CAPTIONS_KEY))
            for name, key in wanted:
                schema = source.lookup(name, True) if source else None
                if schema is None or not schema.has_key(key):
                    return
            settings = [Gio.Settings.new(name) for name, _key in wanted]
            column = self._new_column()
            _count = column.__grefcount__     # or there is nothing to go by
            self._view_settings, self._column = settings, column
            for one, (_name, key) in zip(settings, wanted):
                one.connect("changed::" + key, self._on_view_setting)
            # Last, and after connecting: a setting that was never read since
            # then does not report changes.
            self._read_view_settings()
        except Exception as exc:
            self._only_grid_chosen = False
            _log("cannot tell grid view from list view: %r" % (exc,))

    def _read_view_settings(self):
        preferences, grid = self._view_settings
        self._only_grid_chosen = (
            preferences.get_string(FOLDER_VIEWER_KEY) == GRID_VIEW
            # Someone who has put our sizes under the icons does see them in
            # grid view.  That takes gsettings: Nautilus' own dialog writes
            # the column's name there, which shows nothing (46.4).
            and ATTRIBUTE not in grid.get_strv(CAPTIONS_KEY))

    def _on_view_setting(self, _settings, _key):
        """A window switched its view, or the captions changed."""
        try:
            self._read_view_settings()
        except Exception as exc:
            self._only_grid_chosen = False
            _log("cannot read the view settings: %r" % (exc,))
        if self._view_id is not None:
            GLib.source_remove(self._view_id)
        self._view_id = GLib.timeout_add(VIEW_SWITCH_MS, self._on_view_settled)

    def _on_view_settled(self):
        self._view_id = None
        self._list_in_view()
        return GLib.SOURCE_REMOVE

    def _list_in_view(self):
        """Main thread: could any window be showing a list?  Else, stop.

        The setting is only what was chosen last, in any window; the others
        keep the view they have.  But every list view holds a reference to
        each column for as long as it exists, shown or not
        (factory_to_column_map in nautilus-list-view.c, read in 43.0, 46.4,
        48.3, 49.2 and 50.0, and counted in a real 46.4).  So it takes both:
        grid view chosen last, and nobody left holding our column.

        Nothing tells when the last list goes away if grid view was chosen
        before that, in another window.  So this is asked wherever there would
        be work to do, for every file shown, and has to stay this cheap.
        """
        try:
            listed = (not self._only_grid_chosen
                      or self._column.__grefcount__ > COLUMN_HOLDERS)
        except Exception as exc:
            _log("cannot count the list views: %r" % (exc,))
            listed = True
        if listed != self._listed:
            self._listed = listed
            if listed:
                self._ask_about_unseen()
            else:
                self._stop_everything()
        return listed

    def _stop_everything(self):
        """The last list is gone: drop all work, and note whom to ask again.

        What is known about when a folder was last measured goes too.  From
        here on nothing is watched, so each one has to be measured again when
        it is shown in a list again, even if that is a second from now.

        Up to WORKER_COUNT measurements are running and cannot be called back.
        The new epoch is how _on_result will know them.
        """
        self._epoch += 1
        while True:
            try:
                job = self._work_queue.get_nowait()
            except queue.Empty:
                break
            if job[0] == "scan":
                self._scans_pending -= 1      # it will not come back

        for path, file_info in self._rows.items():
            self._remember_unseen(path, file_info)
        for path, file_infos in self._jobs.items():
            for file_info in file_infos:
                self._remember_unseen(path, file_info)
        self._drop_tracker()                  # and it says nothing any more
        self._left_pending.clear()
        for state in (self._rows, self._jobs, self._queued_at, self._requeues,
                      self._awaiting_reread, self._refresh_due, self._scanned,
                      self._verified, self._cost):
            state.clear()

        for timer in (self._refresh_id, self._watch_id, self._asked_id,
                      self._remote_id):
            if timer is not None:
                GLib.source_remove(timer)
        self._refresh_id = self._watch_id = None
        self._asked_id = self._remote_id = None
        self._watch_free = WATCHES_AT_ONCE
        for watches in (self._monitors, self._deep):
            for monitor in watches.values():
                if monitor is not None:       # None is one not created yet
                    monitor.cancel()
            watches.clear()
        _log("only grid views left: stopped; %d folder(s) to ask about later"
             % len(self._unseen))

    def _remember_unseen(self, path, file_info):
        """Note a folder shown in grid view, to be asked about in a list.

        Nautilus does not ask again when a window switches to list view, so
        without this its sizes would stay missing.  Weakly, because holding a
        FileInfo keeps it alive, and there is no limit here: with 2,000
        folders in view all 2,000 have to get their size later.
        """
        self._unseen[path] = file_info.weak_ref()
        if len(self._unseen) >= self._unseen_prune_at:
            for old in [p for p, ref in self._unseen.items() if ref() is None]:
                del self._unseen[old]
            self._unseen_prune_at = max(UNSEEN_PRUNE_AT, 2 * len(self._unseen))

    def _ask_about_unseen(self):
        """There is a list again: have Nautilus ask about what it shows.

        Not from here, which may be the middle of Nautilus asking.
        """
        _log("a list may be in view: asking about %d folder(s)"
             % len(self._unseen))
        if self._ask_id is None:
            self._ask_id = GLib.idle_add(self._ask_some,
                                         priority=GLib.PRIORITY_DEFAULT)

    def _ask_some(self):
        """Main thread: DRAIN_BUDGET_S worth of them, then the next lot.

        invalidate_extension_info() may well come straight back to _fill_in,
        so what is asked about leaves the dict first.
        """
        deadline = time.monotonic() + DRAIN_BUDGET_S
        while self._unseen and self._list_in_view():
            if time.monotonic() >= deadline:
                return GLib.SOURCE_CONTINUE
            path, reference = self._unseen.popitem(last=False)
            file_info = reference()
            if file_info is None:
                continue                      # its window went elsewhere
            try:
                file_info.invalidate_extension_info()
            except Exception as exc:
                _log("invalidate for %s failed: %r" % (path, exc))
        self._ask_id = None
        return GLib.SOURCE_REMOVE

    # -- background work -----------------------------------------------------

    def _enqueue(self, path, mtime_ns, file_info):
        """Queue a measurement for `path`, or join one already running."""
        waiters = self._jobs.get(path)
        if waiters is not None:
            if file_info not in waiters:
                waiters.append(file_info)    # already being measured
            return

        self._jobs[path] = [file_info]
        self._queued_at[path] = time.monotonic()
        self._start_workers()
        self._work_queue.put(("measure", path, mtime_ns, self._epoch))
        self._start_watchdog()
        if self._is_remote(path):
            self._start_remote_timer()
        _log("queued %s" % (path,))

    def _start_watchdog(self):
        if self._watchdog_id is None:
            self._watchdog_id = GLib.timeout_add_seconds(
                WATCHDOG_INTERVAL_S, self._watchdog)

    def _watchdog(self):
        """Re-queue jobs that vanished, and stop once the queue drains.

        Belt and braces for the failure this version is about: if a job has
        been outstanding far longer than any real measurement takes, the work
        was lost rather than delayed.  Measurements here run in about a
        second, so STUCK_SECONDS is orders of magnitude clear of normal --
        this should never fire, and if it does the log says so plainly.

        Re-queueing is capped at REQUEUE_LIMIT per path, because "stuck" and
        "genuinely slower than STUCK_SECONDS" are indistinguishable from here.
        Uncapped, a folder big enough to take a minute would be re-queued
        every STUCK_SECONDS forever: each copy occupies one of four workers
        measuring the very same tree, the queue grows without bound, and the
        pool that is meant to be the safety net becomes the failure.

        Dropping the job costs less than it sounds like.  The measurement that
        was merely slow is still running, and _on_result caches its answer
        whether anything is still waiting for it or not -- so the next time
        Nautilus asks about that folder it gets a cache hit and the real size.
        Until then the cell reads "Calculating...", which is exactly what it
        was going to say anyway.
        """
        if not self._jobs:
            self._watchdog_id = None
            return GLib.SOURCE_REMOVE

        now = time.monotonic()
        for path, queued_at in list(self._queued_at.items()):
            if path not in self._jobs or now - queued_at < STUCK_SECONDS:
                continue

            attempts = self._requeues.get(path, 0)
            if attempts >= REQUEUE_LIMIT:
                _log("job for %s still outstanding after %d re-queues; "
                     "dropping it (measurement is slow, not lost)"
                     % (path, attempts))
                self._forget_job(path)
                continue

            _log("job for %s stuck for %.0fs; re-queueing (%d live workers)"
                 % (path, now - queued_at, len(self._workers)))
            try:
                mtime_ns = os.lstat(path).st_mtime_ns
            except OSError:
                self._forget_job(path)
                continue                      # folder went away; drop the job

            self._queued_at[path] = now
            self._requeues[path] = attempts + 1
            self._start_workers()
            self._work_queue.put(("measure", path, mtime_ns, self._epoch))

        return GLib.SOURCE_CONTINUE

    def _forget_job(self, path):
        """Drop all bookkeeping for a job that will not be completed."""
        self._jobs.pop(path, None)
        self._queued_at.pop(path, None)
        self._requeues.pop(path, None)
        self._awaiting_reread.discard(path)

    def _pump_start(self):
        """Main thread: work was queued, or some of it has just finished."""
        if self._pump_id is None:
            self._pump_id = GLib.timeout_add(PUMP_INTERVAL_MS, self._pump)
        self._pump_fast_quiet = 0
        if self._pump_fast_id is None:
            # Below the priority of input and drawing: this one is for the
            # moments the main thread has nothing to do.  When it is busy,
            # _pump still gets its turn.
            self._pump_fast_id = GLib.timeout_add(
                PUMP_FAST_INTERVAL_MS, self._pump_fast,
                priority=GLib.PRIORITY_DEFAULT_IDLE)

    def _busy(self):
        return (bool(self._jobs) or self._scans_pending > 0
                or bool(self._left_pending)
                or self._saves_pending > 0 or not self._cache_loaded)

    def _pump(self):
        """Main thread: let worker threads have the GIL while there is work.

        nautilus-python starts Python with Py_Initialize() and never calls
        PyEval_SaveThread(), in 4.0 and in 4.1.0 alike.  So Nautilus' main
        thread holds the GIL from then on, including while it sits idle in
        its main loop waiting for input, and a worker thread that needs the
        GIL simply waits.  It gets it only in the moments the main thread
        happens to be running Python -- a callback, a timer, you doing
        something -- and every measurement needs the GIL more than once.

        Measured inside a real Nautilus 46.4: an EMPTY folder took 10.11s to
        measure, then 4.00s, then 0.00s.  The same folder takes 0.0013s from
        a plain Python process.  The 10.11s was two ticks of the 5s watchdog,
        the 4.00s ended when the next folder was created, and the 0.00s was
        measured while Nautilus was busy anyway.  The worker was never slow;
        it was waiting for the GIL.  That goes a long way to explaining this
        file's history of "Calculating..." that took an age to go away.

        The proper fix is PyEval_SaveThread() after start-up, and that has to
        happen in nautilus-python's C, not from inside a Python module that
        is itself running under the GIL.  So instead: while there is work
        outstanding, sleep for a millisecond every PUMP_INTERVAL_MS.
        time.sleep() releases the GIL, a waiting worker takes it, and the
        work gets done at its real speed.  When the work drains the timer
        stops, so an idle Nautilus pays nothing at all.
        """
        if not self._busy():
            self._pump_id = None
            return GLib.SOURCE_REMOVE
        time.sleep(PUMP_SLEEP_S)
        return GLib.SOURCE_CONTINUE

    def _pump_fast(self):
        """Main thread: the same as _pump, more often, while it pays off.

        At one tick every PUMP_INTERVAL_MS, a worker that finishes while the
        main thread is idle waits up to that long to say so.  Measured with a
        main loop that holds the GIL the way nautilus-python's does: one
        small folder took 20.6ms from question to answer, and takes 2.3ms
        with this.  So tick much faster while results keep coming, and stop
        after PUMP_FAST_QUIET_TICKS without one: then the workers are inside
        long measurements, which run without the GIL, and _pump on its own is
        enough, at the price it always had.
        """
        self._pump_fast_quiet += 1
        if (self._pump_fast_quiet > PUMP_FAST_QUIET_TICKS
                or not self._busy()):
            self._pump_fast_id = None
            return GLib.SOURCE_REMOVE
        time.sleep(PUMP_SLEEP_S)
        return GLib.SOURCE_CONTINUE

    def _start_workers(self):
        """Ensure WORKER_COUNT live workers, replacing any that have died.

        Called on every enqueue rather than once, so the pool heals itself.
        A pool that silently shrinks to zero looks exactly like "the extension
        stopped working": jobs queue up and nothing ever measures them, with
        no error in sight.  That happened, so it is now impossible.
        """
        self._workers = [t for t in self._workers if t.is_alive()]
        while len(self._workers) < WORKER_COUNT:
            thread = threading.Thread(
                target=self._worker_loop,
                name="show-folder-size-%d" % len(self._workers),
                daemon=True,
            )
            thread.start()
            self._workers.append(thread)
        self._pump_start()

    def _worker_loop(self):
        """Worker thread: measure, then hand the result to the main thread.

        Touches no GTK/Nautilus object -- the only crossing point back is
        _hand_over().

        The entire body is guarded.  Anything that escapes here kills this
        thread permanently and silently, and four such deaths leave the queue
        filling up forever.  Nothing is worth that, so nothing is allowed out.
        """
        while True:
            try:
                job = self._work_queue.get()
                if job[0] == "scan":
                    # A row that is gone by now gets no watches, so do not
                    # read its tree.  Only a lookup, so safe from here; and
                    # if the row comes back it is scanned anew, because
                    # whatever drops a row forgets that it was scanned.
                    root = job[1]
                    found = []
                    if root in self._rows:
                        found = _small_tree(root, DEEP_SCAN_LIMIT)
                    self._hand_over(self._on_scanned, root, found)
                    continue
                if job[0] == "left":
                    started = time.monotonic()
                    num_bytes, partial = -1, True
                    try:
                        num_bytes, partial = directory_size(job[1])
                    except Exception as exc:
                        _log("measure of %s failed: %r" % (job[1], exc))
                    self._hand_over(self._on_left, job[1], num_bytes, partial,
                                    time.monotonic() - started, job[2])
                    continue
                _kind, path, mtime_ns, epoch = job
                started = time.monotonic()
                if _DEBUG:
                    _log("start %s" % (path,))

                num_bytes, partial = -1, False
                try:
                    num_bytes, partial = directory_size(path)
                except GLib.Error as error:
                    _log("measure of %s failed: %s" % (path, error.message))
                except Exception as exc:
                    _log("measure of %s failed: %r" % (path, exc))

                seconds = time.monotonic() - started
                if _DEBUG:
                    _log("measured %s in %.2fs -> %s"
                         % (path, seconds, format_size(num_bytes)
                            if num_bytes >= 0 else "failed"))
                self._hand_over(self._on_result, path, mtime_ns, num_bytes,
                                seconds, epoch, partial)
            except Exception as exc:                  # never let a worker die
                _log("worker recovered from %r" % (exc,))
                # Everything above is already guarded, so reaching here means
                # the queue or _hand_over itself failed.  If that is persistent,
                # an unpaused loop spins a core at 100% inside the file
                # manager and the only symptom is a hot laptop.  Surviving is
                # the point; surviving quietly and cheaply is the whole point.
                time.sleep(WORKER_BACKOFF_S)

    def _hand_over(self, callback, *args):
        """Worker thread: have the main thread run callback(*args), soon.

        One _drain for everything that is waiting, rather than a main loop
        source per result.  GLib.idle_add() is documented as thread-safe, and
        so are a deque's append and popleft.

        Append first, look at the flag second; _drain clears the flag first
        and looks at the deque second.  So whichever way the two interleave,
        one of them sees the other.  The worst that can happen is a _drain
        too many, which finds nothing to do.
        """
        self._inbox.append((callback, args))
        if self._drain_due:
            return
        self._drain_due = True
        try:
            # PRIORITY_DEFAULT, not PRIORITY_DEFAULT_IDLE: a busy Nautilus
            # main loop will starve idle-priority callbacks indefinitely.
            GLib.idle_add(self._drain, priority=GLib.PRIORITY_DEFAULT)
        except Exception:
            self._drain_due = False     # or nothing would be delivered again
            raise

    def _drain(self):
        """Main thread: run what the workers handed over.

        For DRAIN_BUDGET_S at most, then the main loop gets a turn -- clicks,
        keys, timers -- before the rest.  Results can arrive as fast as they
        are handled here, and going on until there are none left would leave
        the window deaf meanwhile.
        """
        self._pump_start()                      # workers are finishing things
        deadline = time.monotonic() + DRAIN_BUDGET_S
        while time.monotonic() < deadline:
            try:
                callback, args = self._inbox.popleft()
            except IndexError:
                self._drain_due = False         # before the check: see above
                if not self._inbox:
                    return GLib.SOURCE_REMOVE
                self._drain_due = True
                continue
            try:
                callback(*args)
            except Exception:
                # Where an exception from a GLib callback would have gone
                # anyway.  It must not take the rest of the inbox with it.
                try:
                    sys.excepthook(*sys.exc_info())
                except Exception:
                    pass
        return GLib.SOURCE_CONTINUE

    def _on_result(self, path, mtime_ns, num_bytes, seconds=0.0, epoch=None,
                   partial=False):
        """Main thread: cache the answer, and put it in the cell."""
        # A measurement begun before everything was stopped is worth keeping,
        # but it proves nothing: nobody watched the folder since.  And if the
        # folder is in a list again, it is being measured again, and the cell
        # is waiting for that answer, not for this one.
        wanted = (self._list_in_view()
                  and (epoch is None or epoch == self._epoch))
        if wanted:
            if path in self._rows:
                self._cost[path] = seconds
            self._verified[path] = time.monotonic()
            self._verified.move_to_end(path)
            while len(self._verified) > VERIFIED_LIMIT:
                self._verified.popitem(last=False)
        elif path in self._verified:
            return GLib.SOURCE_REMOVE       # that answer is already in
        if path in self._live:
            # The tracker has taken over meanwhile, and its number is newer.
            for state in (self._jobs, self._queued_at, self._requeues):
                state.pop(path, None)
            return GLib.SOURCE_REMOVE
        if partial is None:
            # The worker could not tell: keep the mark if there was one.
            partial = len(self._cache.get(path, ())) > 2
        self._cache[path] = (mtime_ns, num_bytes, True) if partial \
            else (mtime_ns, num_bytes)
        self._cache.move_to_end(path)
        self._dirty_shards.add(shard_for(path))
        while len(self._cache) > CACHE_LIMIT:
            evicted, _value = self._cache.popitem(last=False)
            # The evicted entry is still in its shard file, so that shard has
            # to be rewritten or the next load brings it straight back.
            self._dirty_shards.add(shard_for(evicted))
        self._schedule_save()
        if not wanted:
            return GLib.SOURCE_REMOVE
        self._watch(path)
        if path in self._rows:
            self._scan_tree(path)

        text = cell_value(num_bytes, partial=partial) \
            if num_bytes >= 0 else ""
        self._queued_at.pop(path, None)
        self._requeues.pop(path, None)
        # A re-queued job can land twice.  The second arrival finds no
        # waiters, updates the cache (harmlessly, with the same answer) and
        # touches no cell, which is exactly what should happen.
        file_infos = self._jobs.pop(path, [])
        if not file_infos:
            return GLib.SOURCE_REMOVE

        # The folder being viewed has to outlast the rows in it: with more
        # rows than MONITOR_LIMIT, each one watched above pushes out the
        # watch that was used longest ago.  See _resolve for what it is for.
        self._watch(os.path.dirname(path))

        missed = [file_info for file_info in file_infos
                  if not self._write_cell(file_info, text)]

        # Until the watch above there was nothing to say that the folder
        # changed while it was being measured.  If it did, this number is
        # already old: have Nautilus ask again, and if the folder is still on
        # screen it does, and _resolve sees the new mtime and re-measures.
        try:
            changed = os.lstat(path).st_mtime_ns != mtime_ns
        except OSError:
            changed = True                      # gone; _resolve blanks it
        if changed:
            missed = file_infos

        if missed:
            self._awaiting_reread.add(path)
            self._nudge(path, missed, 1)

        return GLib.SOURCE_REMOVE

    def _write_cell(self, file_info, text):
        """Put `text` in a row's cell.  True if it is certainly there.

        add_string_attribute() stores the value where the cell reads it, and
        then tells the view that the file changed, which redraws and re-sorts
        the row.  (nautilus-file.c, add_string_attribute() and
        nautilus_file_get_string_attribute_q(); the same in Nautilus 3.36.3,
        42.6, 46.4 and 50.0.)  So reading it back is enough to know, and a
        cell that already says this is best left alone: telling the view
        about a change that is none only makes it sort and draw for nothing.
        """
        if self._cell_text(file_info) == text:
            return True
        try:
            file_info.add_string_attribute(ATTRIBUTE, text)
        except Exception as exc:
            _log("writing a cell failed: %r" % (exc,))
            return False
        return self._cell_text(file_info) == text

    @staticmethod
    def _cell_text(file_info):
        """What a row's cell says now, or None if that cannot be told."""
        try:
            return file_info.get_string_attribute(ATTRIBUTE)
        except Exception as exc:
            _log("reading a cell failed: %r" % (exc,))
            return None

    # -- persistence ---------------------------------------------------------

    def _schedule_save(self):
        """Write the cache after things go quiet, not on every result.

        Measuring one directory can produce dozens of results in a second;
        writing the whole file each time would be pointless churn.
        """
        self._dirty = True
        # Not before the cache has finished loading.  Saving first would write
        # the handful of entries measured so far OVER the full file that is
        # still being read, destroying it.
        if CACHE_PATH and self._save_id is None and self._cache_loaded:
            self._save_id = GLib.timeout_add_seconds(SAVE_DELAY_S, self._save)

    def _save(self):
        self._save_id = None
        if not self._dirty:
            return GLib.SOURCE_REMOVE
        self._dirty = False

        # Take the dirty set now and hand it over.  Anything measured from
        # here on marks its shard again and gets written by the next save.
        shards = self._dirty_shards
        self._dirty_shards = set()

        # One exception to writing only what changed: while the pre-shard
        # sizes.json is still on disk, write everything, because that is what
        # lets save_cache retire it. It happens once, on the first save after
        # upgrading.
        if CACHE_PATH and os.path.exists(CACHE_PATH):
            shards = None

        self._saves_pending += 1
        threading.Thread(target=self._save_worker, args=(shards,),
                         name="show-folder-size-save", daemon=True).start()
        self._pump_start()
        return GLib.SOURCE_REMOVE

    def _save_worker(self, shards):
        """Snapshot and write, both off the main thread.

        The snapshot used to be taken here on the MAIN thread, as
        OrderedDict(self._cache), on the reasoning that the writer must not
        iterate a dict the main thread is mutating.  At 20000 entries that
        copy was unnoticeable.  At CACHE_LIMIT it measures 539ms -- a
        half-second freeze of the file manager every time the cache is
        written, which is a far worse bug than the one it was avoiding.

        list() over a dict view is a C loop that never runs Python code, so it
        never drops the GIL, so it cannot observe a half-applied mutation:
        833,000 mutations against 64 concurrent snapshots produced no
        RuntimeError and no short reads.  The snapshot is therefore taken
        here, on the worker, and the main thread pays nothing at all.

        It is not a point-in-time snapshot of the whole cache, and does not
        need to be.  Entries are independent, and one that is a moment stale
        fails its mtime check and gets measured again.
        """
        failed = None
        try:
            if not save_cache(list(self._cache.items()), shards=shards):
                failed = shards
        except Exception as exc:
            _log("save failed: %r" % (exc,))
            failed = shards
        # Always report back, success included: the pump keeps the GIL
        # moving until every save thread has finished, and it can only know
        # this one has if it hears so.
        GLib.idle_add(self._on_saved, failed, priority=GLib.PRIORITY_DEFAULT)

    def _on_saved(self, failed):
        """Main thread: a save finished.  Re-mark any shard it could not write.

        A shard that failed to write is still stale on disk, and its dirty
        mark has already been taken.  Put it back, or the entry sits
        unwritten until something unrelated happens to touch that shard.
        """
        self._saves_pending -= 1
        if failed:
            self._requeue_shards(failed)
        return GLib.SOURCE_REMOVE

    def _requeue_shards(self, shards):
        self._dirty_shards.update(shards)
        self._schedule_save()
        return GLib.SOURCE_REMOVE

    # -- filesystem monitoring -----------------------------------------------

    def _watch(self, path):
        """Watch `path` for changes, bounded and least-recently-used.

        This takes the place in the LRU order.  Unless there are only a few,
        _create_watches does the expensive part shortly afterwards, for the
        places still held by then.
        """
        if not self._listed:
            return
        if path in self._monitors:
            self._monitors.move_to_end(path)
            return
        # Promote rather than duplicate: a folder watched from below as part
        # of a small tree has become a row, and two monitors on one directory
        # would report every change twice.
        monitor = self._deep.pop(path, None)
        self._monitors[path] = monitor
        if monitor is None:
            self._fill_place(self._monitors, path)

        while len(self._monitors) > MONITOR_LIMIT:
            old_path, old_monitor = self._monitors.popitem(last=False)
            if old_monitor is not None:
                old_monitor.cancel()
                _log("stopped watching %s (limit reached)" % old_path)

    def _watch_deep(self, path):
        """Watch a directory BELOW a row, in its own LRU budget.

        Kept apart from _monitors so that one big-but-under-the-limit tree
        cannot evict the watches on the rows you are actually looking at.
        """
        if path in self._monitors:
            return                        # already watched, as a row
        if path in self._deep:
            self._deep.move_to_end(path)
            return
        self._deep[path] = None
        self._fill_place(self._deep, path)

        while len(self._deep) > DEEP_WATCH_LIMIT:
            _old_path, old_monitor = self._deep.popitem(last=False)
            if old_monitor is not None:
                old_monitor.cancel()

    def _fill_place(self, watches, path):
        """Create the monitor for a None in `watches`, now or in a moment."""
        if self._watch_free > 0:
            self._watch_free -= 1
            watches[path] = self._new_monitor(path)
            if watches[path] is None:
                del watches[path]         # so that a later _watch tries again
        # Also when nothing waits: _create_watches is what allows more to be
        # created at once again.  PRIORITY_DEFAULT, which is what timeout_add
        # uses: an idle callback would be starved by a busy Nautilus for as
        # long as it is busy.
        if self._watch_id is None:
            self._watch_since = time.time_ns()
            self._watch_id = GLib.timeout_add(WATCH_DELAY_MS,
                                              self._create_watches)

    def _create_watches(self):
        """Timer: create the monitors that were asked for and not evicted.

        Newest first.  The folder being viewed is touched again for every row
        in it, so it is always among the first, and in a folder still being
        loaded the oldest are the ones about to be evicted anyway.
        """
        if not self._list_in_view():
            return GLib.SOURCE_REMOVE     # and nothing is waiting any more
        deadline = time.monotonic() + WATCH_BUDGET_S
        for watches in (self._monitors, self._deep):
            waiting = [path for path, monitor in reversed(watches.items())
                       if monitor is None]
            for path in waiting:
                self._create_watch(watches, path)
                if time.monotonic() >= deadline:
                    return GLib.SOURCE_CONTINUE     # the rest next time
        self._watch_id = None
        self._watch_free = WATCHES_AT_ONCE
        return GLib.SOURCE_REMOVE

    def _create_watch(self, watches, path):
        """Replace one None in `watches` by a monitor, or drop it."""
        changed_ns = 0
        try:
            changed_ns = os.stat(path).st_mtime_ns
        except (FileNotFoundError, NotADirectoryError):
            # Deleted while it waited.  GIO would accept the path all the
            # same, and hold a slot for a folder that is not there.
            del watches[path]
            return
        except (OSError, ValueError):
            pass                          # not ours to judge; let GIO try

        monitor = self._new_monitor(path)
        if monitor is None:
            del watches[path]             # so that a later _watch tries again
            return
        watches[path] = monitor

        # Something added or deleted in there while the watch was waiting
        # raised no event, so treat it as one.  The 10ms are because file
        # times come from a clock that ticks only every few of them, and the
        # upper bound is for folders dated in the future.
        if self._watch_since - 10_000_000 <= changed_ns <= time.time_ns():
            self._on_fs_change(monitor, Gio.File.new_for_path(path), None,
                               Gio.FileMonitorEvent.CHANGED)

    def _new_monitor(self, path):
        try:
            monitor = Gio.File.new_for_path(path).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None)
        except Exception as error:
            # Not only GLib.Error: anything that got out of the timer would
            # end it, and with it every watch still waiting to be created.
            _log("cannot watch %s: %s" % (path, error))
            return None
        monitor.connect("changed", self._on_fs_change)
        return monitor

    def _scan_tree(self, path):
        """Once per row: list its tree on a worker, then watch it if small.

        On a worker because even a bounded listing is directory reads, and
        _resolve runs on the GTK main thread.  The monitors themselves are
        created back on the main thread, after _on_scanned: a GFileMonitor emits
        "changed" in the main context of the thread that created it, and a
        worker thread has no main loop to deliver it to.
        """
        if not self._listed or path in self._scanned:
            return
        self._scanned.add(path)
        self._scans_pending += 1
        self._start_workers()
        self._work_queue.put(("scan", path))

    def _on_scanned(self, root, found):
        """Main thread: arm the watches a scan found, if the tree was small."""
        self._scans_pending -= 1
        if root not in self._rows:
            return GLib.SOURCE_REMOVE       # scrolled away or closed meanwhile
        if found is None:
            # A tree can outgrow the limit after it was first scanned -- say,
            # caught halfway through an archive extracting into it.  Then the
            # watches armed on that earlier, smaller listing have to go too,
            # or "top only" is not true and they sit in the budget until LRU
            # eviction happens to reach them.
            prefix = root.rstrip(os.sep) + os.sep
            for path in [p for p in self._deep if p.startswith(prefix)]:
                monitor = self._deep.pop(path)
                if monitor is not None:
                    monitor.cancel()
            _log("%s has more than %d folders; watching it at the top only"
                 % (root, DEEP_SCAN_LIMIT))
            return GLib.SOURCE_REMOVE
        for directory in found:
            self._watch_deep(directory)
        if found:
            _log("watching %d folder(s) below %s" % (len(found), root))
        return GLib.SOURCE_REMOVE

    def _invalidate(self, path, remove=False):
        """Mark a cached total out of date, or drop it.  True if it changed.

        Marking keeps the number, and with it the mark of one that is too
        low: it is still the best thing to show until the new one is measured
        (see _resolve).  Only a folder that is actually gone is dropped --
        keeping an entry for a deleted directory would write it back to disk
        and carry it forever.
        """
        cached = self._cache.get(path)
        if cached is None:
            return False
        if remove:
            del self._cache[path]
        elif cached[0] == STALE_MTIME:
            return False
        else:
            self._cache[path] = (STALE_MTIME,) + cached[1:]
        self._dirty_shards.add(shard_for(path))
        return True

    def _on_fs_change(self, _monitor, changed_file, _other, event_type):
        """Something changed under a watched directory: re-measure and redraw.

        A watch only sees direct children, so the change is attributed to the
        containing directory and then walked up: a file written three levels
        down changes the total of every ancestor, and updating only the
        immediate one would leave the folder you are actually looking at
        showing a stale number.

        Marking the totals stale is only half of it, and for a long time it
        was the only half.  Nautilus does not ask an extension for a value
        again unless it thinks the file itself changed, and a file written
        INSIDE a folder does not make Nautilus think the folder changed -- it
        watches the directory you are viewing, not the folders in it.  So the
        stale total was thrown away and the cell kept showing it until you
        navigated away and back.  _schedule_refresh closes that loop.
        """
        if event_type == Gio.FileMonitorEvent.CHANGES_DONE_HINT:
            return                       # already handled by the CHANGED event
        if not self._list_in_view():
            return                       # and this watch is gone now

        path = changed_file.get_path()
        if not path:
            return

        gone = event_type in (Gio.FileMonitorEvent.DELETED,
                              Gio.FileMonitorEvent.MOVED_OUT)

        # The changed thing itself, then every ancestor.  The changed thing
        # is looked up unconditionally rather than after an isdir() check:
        # that was a stat syscall per event -- and there is one event per
        # write, so a single download can fire hundreds -- and wrong in the
        # case that matters, because a directory that has just been DELETED
        # is no longer a directory.  A path that names a file is simply not a
        # key here, so looking it up costs nothing.
        affected = [path]
        directory = os.path.dirname(path)
        while True:
            affected.append(directory)
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent

        changed = 0
        for index, candidate in enumerate(affected):
            if self._invalidate(candidate, remove=gone and index == 0):
                changed += 1

        # A watched directory that goes away keeps its GFileMonitor alive
        # otherwise, holding an inotify watch on a dead inode and a slot
        # against the limit that nothing will ever reclaim, since the LRU
        # eviction only runs when a *new* watch is added.
        if gone:
            for watches in (self._monitors, self._deep):
                monitor = watches.pop(path, None)
                if monitor is not None:
                    monitor.cancel()
                    _log("stopped watching %s (it is gone)" % path)
            self._rows.pop(path, None)
            self._cost.pop(path, None)
            self._scanned.discard(path)
            self._forget_tracked(path)

        if changed:
            self._schedule_save()
            _log("%s changed; %d cached total(s) out of date" % (path, changed))
        self._schedule_refresh(affected[1:] if gone else affected)

    def _refresh_wait(self, path, now):
        """Seconds until the row `path` may be measured again; <= 0 is now.

        The interval grows with what the last measurement cost, so a big
        folder is re-measured less often than a small one and never keeps a
        worker permanently busy.  It runs from the START of that measurement:
        from its end, a folder that takes 2s would be updated every 10s
        during a download instead of every 8s.
        """
        cost = self._cost.get(path, 0.0)
        interval = min(REFRESH_MAX_MS,
                       max(REFRESH_MIN_MS,
                           cost * REFRESH_COST_FACTOR * 1000)) / 1000.0
        if path in self._jobs:
            # Being measured right now, so there is nothing to do but look
            # again later: when the interval is up, and if it is still being
            # measured then, a whole interval after that.
            wait = self._queued_at.get(path, now) + interval - now
            return wait if wait > 0 else interval
        checked = self._verified.get(path)
        if checked is None:
            return 0.0                    # never measured in this session
        return checked - cost + interval - now

    def _schedule_refresh(self, paths, soonest=REFRESH_GROUP_MS / 1000.0):
        """Re-measure the rows among `paths`, throttled.

        Throttled, not debounced.  A debounce waits for quiet, so a folder
        receiving a long download would show its old size until the download
        finished; a throttle updates it as it goes.  And throttled from the
        last measurement, not from the change: a folder that has been quiet
        for longer than its interval only waits REFRESH_GROUP_MS.

        There is one timer, set for whichever row may be measured first, and
        _refresh_rows leaves the others for later.  So a big folder waiting
        out its 30 seconds does not hold up a small one beside it.
        """
        # A row that is already due has been counted in the pending timer.
        due = [path for path in paths
               if path in self._rows and path not in self._refresh_due
               and path not in self._live]
        if not due:
            return
        self._refresh_due.update(due)
        now = time.monotonic()
        wait = max(soonest,
                   min(self._refresh_wait(path, now) for path in due))
        if self._refresh_id is not None:
            if now + wait >= self._refresh_at:
                return
            GLib.source_remove(self._refresh_id)
        self._refresh_at = now + wait
        # Rounded up: a timer that is a fraction early would find the row not
        # quite allowed yet and have to be set again.
        self._refresh_id = GLib.timeout_add(int(wait * 1000) + 1,
                                            self._refresh_rows)

    def _refresh_rows(self):
        """Timer: queue a fresh measurement for each changed row it may.

        This queues the work directly instead of calling
        invalidate_extension_info() and waiting for Nautilus to ask, which
        is the round trip that proved unreliable enough to need _nudge.  The
        cell keeps its old number meanwhile; _on_result writes the new one,
        exactly as for any other measurement.
        """
        self._refresh_id = None
        if not self._list_in_view():
            return GLib.SOURCE_REMOVE
        due, self._refresh_due = self._refresh_due, set()
        now = time.monotonic()
        later = []
        for path in due:
            file_info = self._rows.get(path)
            if file_info is None:
                continue
            if self._refresh_wait(path, now) > 0:
                # Either measured too recently, or being measured right now.
                # A measurement already in flight may have started before
                # the change and would cache the old answer.  Come back for
                # this one once it lands rather than joining it.
                later.append(path)
                continue
            try:
                mtime_ns = os.lstat(path).st_mtime_ns
            except OSError:
                continue                          # gone; its event says so
            self._scanned.discard(path)           # it may have new folders
            self._enqueue(path, mtime_ns, file_info)
        if later:
            # Their burst is over, so there is nothing left to group.
            self._schedule_refresh(later, 0.0)
        return GLib.SOURCE_REMOVE

    def _nudge(self, path, file_infos, attempt):
        """Ask Nautilus to re-read the value, retrying a bounded few times.

        Only for a cell that did not take the value when it was written, or a
        folder that changed while it was being measured; see _on_result.

        invalidate_extension_info() makes Nautilus call us again, and that
        call hits the cache and renders the real size.  A single invalidate
        proved unreliable in earlier versions, so retry -- but stop the moment
        Nautilus actually asks (see _resolve, which discards the key), and
        give up after REFRESH_ATTEMPTS regardless.  Both exits are needed:
        the first keeps this quiet in the normal case, the second stops a
        folder scrolled out of view from retrying forever.
        """
        if path not in self._awaiting_reread:
            return GLib.SOURCE_REMOVE           # Nautilus already came back

        for file_info in file_infos:
            try:
                file_info.invalidate_extension_info()
            except Exception as exc:
                _log("invalidate for %s failed: %r" % (path, exc))

        if attempt >= REFRESH_ATTEMPTS:
            self._awaiting_reread.discard(path)
            _log("gave up nudging %s after %d attempts" % (path, attempt))
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(REFRESH_INTERVAL_MS,
                         self._nudge, path, file_infos, attempt + 1)
        return GLib.SOURCE_REMOVE


# --- self test --------------------------------------------------------------
#
# Running this file directly measures a folder the same way the extension
# does, and reports how long it took.  Use it to tell apart "measuring this
# folder is genuinely slow" from "measuring is fast but Nautilus never shows
# the result":
#
#     python3 show_folder_size.py /path/to/big/folder
#
# If this prints a size in a couple of seconds but the column still says
# "Calculating...", the bug is in delivery, not in measurement.

if __name__ == "__main__":
    targets = sys.argv[1:] or [os.path.expanduser("~")]
    for target in targets:
        print("measuring %s ..." % target, flush=True)

        # Warm the page cache with a throwaway pass of each before timing
        # anything.  Without this the first measurement reads from the disk
        # and the second reads from RAM, so the numbers say nothing about the
        # two methods and everything about which one went first -- on a 6.5 GB
        # cache directory that reported GIO at 18.28s against os.walk at
        # 0.27s, a 68x "difference" that reversed to GIO being 2.1x FASTER
        # once both were warm.  A diagnostic whose entire purpose is telling
        # "measuring is slow" from "delivery is broken" must not be the thing
        # that misleads you.
        print("  warming the cache (timings below are from a second pass,"
              " so they compare) ...", flush=True)
        gio_error = None
        try:
            _measure_with_gio(target, None)
        except GLib.Error:
            pass
        _measure_with_walk(target)

        begin = time.monotonic()
        try:
            gio_bytes = _measure_with_gio(target, None)
        except GLib.Error as err:
            gio_bytes, gio_error = None, err.message
        gio_seconds = time.monotonic() - begin

        if gio_bytes is None:
            print("  GIO          : FAILED (%s)" % gio_error)
        else:
            print("  GIO          : %-12s in %6.2fs   (%d bytes)"
                  % (format_size(gio_bytes), gio_seconds, gio_bytes))

        begin = time.monotonic()
        walk_bytes, partial = _measure_with_walk(target)
        walk_seconds = time.monotonic() - begin
        print("  os.walk      : %-12s in %6.2fs   (%d bytes)"
              % (format_size(walk_bytes), walk_seconds, walk_bytes))
        # Not `gio_bytes or walk_bytes`: an empty folder measures 0, which is
        # falsy, so that reported the fallback's answer for the one case where
        # both are certain to agree -- harmless here, but the same idiom in
        # directory_size() would silently prefer the wrong number.
        shown = walk_bytes if gio_bytes is None else gio_bytes
        cell = cell_value(shown, partial=partial)
        print("  column shows : %s%s"
              % (visible_text(cell),
                 "   (part of it could not be read)" if partial else ""))
        print("  sorts as     : %s"
              % ("%d invisible characters in front of that, so the header"
                 " sorts numerically" % (len(cell) - len(visible_text(cell)))
                 if NUMERIC_SORT else
                 "alphabetically -- numeric_sort is switched off in the"
                 " config"))
