#!/usr/bin/env python3
"""Is this version of the tracker right?  For any program, in any language.

    check_any.py ./tracker              the program to test, and its arguments
    check_any.py python3 tracker.py

Unlike test_tracker.py this knows nothing of the inside.  It starts the
program, changes files, asks through the socket and compares every total with
a slow and simple scan.  "Before it looks" is real: the program is stopped
with SIGSTOP while the changes are made, so it finds them all at once.

README.md says what the program has to understand.  Run this as an ordinary
user: root can read everything, so the cases about closed folders are skipped.
"""
import contextlib
import ctypes
import json
import os
import random
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import traceback

COMMAND = sys.argv[1:] or [sys.executable, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "tracker.py")]
if os.path.exists(COMMAND[0]):
    COMMAND[0] = os.path.abspath(COMMAND[0])
COMMAND[1:] = [os.path.abspath(part) if os.path.isfile(part) else part
               for part in COMMAND[1:]]

fails, passed = [], 0
libc = ctypes.CDLL(None, use_errno=True)


def check(label, got, want=True):
    global passed
    ok = got == want
    passed += ok
    print("  %-66s %s" % (label, "PASS" if ok else "FAIL"), flush=True)
    if not ok:
        if isinstance(got, dict) and isinstance(want, dict):
            got, want = [{key: a[key] for key in sorted(a) if a[key] !=
                          b.get(key)} for a, b in ((got, want), (want, got))]
        fails.append(("%s: wanted %r, got %r" % (label, want, got))[:900])


def write(path, size, mode="wb"):
    with open(path, mode) as f:
        f.write(b"x" * size)


def grow(path, size):
    write(path, size, "ab")


def exchange(first, second):
    if libc.renameat2(-100, os.fsencode(first), -100, os.fsencode(second), 2):
        raise OSError(ctypes.get_errno(), "renameat2")


def scan(top):
    """{directory: (bytes, partial)}, the slow and simple way."""
    def one(path):
        size, partial = 0, not os.access(path, os.R_OK | os.X_OK)
        try:
            names = os.listdir(path)
        except OSError:
            names = []
        for name in names:
            try:
                info = os.lstat(path + "/" + name)
            except OSError:
                partial = True
                continue
            if stat.S_ISDIR(info.st_mode):
                below = one(path + "/" + name)
                size, partial = size + below[0], partial or below[1]
            else:
                size += info.st_size
        totals[path] = (size, partial)
        return totals[path]
    totals = {}
    one(top)
    return totals


class Tracker:
    """The program, running, with one connection to it."""

    def __init__(self, top, *options):
        self.box = tempfile.mkdtemp(prefix="tracker-socket-")
        self.where = self.box + "/s"
        self.process = subprocess.Popen(
            COMMAND + [top, "--socket", self.where, *map(str, options)])
        stop = time.monotonic() + 20
        while True:
            self.client = socket.socket(socket.AF_UNIX)
            try:
                self.client.connect(self.where)
                break
            except OSError:
                self.client.close()
                if self.process.poll() is not None \
                        or time.monotonic() > stop:
                    raise SystemExit("it did not start: %s" % COMMAND)
                time.sleep(0.005)
        self.lines = self.client.makefile("rb")

    def ask(self, what, path=None):
        self.client.sendall(json.dumps(
            {"ask": what, "path": path}).encode() + b"\n")
        return json.loads(self.lines.readline())

    def settle(self, most=15):
        """Until it says twice in a row that it has caught up."""
        stop, quiet = time.monotonic() + most, 0
        while quiet < 2:
            quiet = 0 if self.ask("status")["catching up"] else quiet + 1
            if time.monotonic() > stop:
                fails.append("did not settle: %r" % self.ask("status"))
                return
            time.sleep(0.005)

    def kernel_watches(self):
        count, where = 0, "/proc/%d/fdinfo/" % self.process.pid
        for name in os.listdir(where):
            with open(where + name) as source:
                count += sum(line.startswith("inotify wd:")
                             for line in source)
        return count

    def close(self):
        self.lines.close()
        self.client.close()
        self.process.terminate()
        code = self.process.wait()
        if code not in (0, -signal.SIGTERM):
            fails.append("it ended with %s" % code)
        shutil.rmtree(self.box, ignore_errors=True)


class Case:
    """A tree, what is outside of it, and a tracker that has read it."""

    def __init__(self, prepare=None, *options):
        self.box = os.path.realpath(tempfile.mkdtemp(prefix="tracker-test-"))
        self.top = self.box + "/home"
        self.out = self.box + "/outside"
        os.mkdir(self.top)
        os.mkdir(self.out)
        for name in ("a", "b", "a/deep", "a/deep/er"):
            os.mkdir(self.top + "/" + name)
            write("%s/%s/file" % (self.top, name), 100)
        if prepare:
            prepare(self)
        self.tracker = Tracker(self.top, *options)
        self.ask = self.tracker.ask
        self.settle = self.tracker.settle
        self.settle()

    def __enter__(self):
        os.chdir(self.top)
        return self

    def __exit__(self, *_):
        self.tracker.close()
        os.chdir("/")
        for path, dirs, _files in os.walk(self.box):
            for name in dirs:
                if not os.path.islink(os.path.join(path, name)):
                    os.chmod(os.path.join(path, name), 0o755)
        shutil.rmtree(self.box)

    @contextlib.contextmanager
    def stopped(self):
        """What happens in here, it finds all at once."""
        process = self.tracker.process
        process.send_signal(signal.SIGSTOP)
        while open("/proc/%d/stat" % process.pid).read().rsplit(
                ")", 1)[1].split()[0] != "T":
            time.sleep(0.001)
        yield
        process.send_signal(signal.SIGCONT)

    def right(self, label):
        self.settle()
        rows = self.ask("totals", self.top).get("totals", {})
        got = {path: (row[0], bool(row[1])) for path, row in rows.items()}
        # Not json: a name need not be UTF-8, and json has its own way there.
        want = scan(self.top)
        for path in set(got) - set(want):
            if got[path] == (0, True):
                del got[path]       # its name can be seen, and nothing else
        check(label, got, want)

    def total(self, name=""):
        return self.ask("total", os.path.join(self.top, name).rstrip("/")
                        ).get("bytes")

    def status(self, name=""):
        return self.ask("total", os.path.join(self.top, name).rstrip("/")
                        ).get("status")


def counting():
    print("counting")


    def odd_things(case):
        os.symlink("/etc", case.top + "/link-to-folder")
        os.symlink("nowhere", case.top + "/a/dangling")
        os.link(case.top + "/a/file", case.top + "/b/second-name")
        os.mkfifo(case.top + "/pipe")
        write(os.fsencode(case.top) + b"/not \xff utf-8", 7)
        write(case.top + "/new\nline", 9)
        write(case.top + '/quote " and \\ back', 11)
        os.mkdir(case.top + "/empty")
        os.mkdir(os.fsencode(case.top) + b"/folder \xfe\xc3\xa9 \xe2\x82\xac")
        write(os.fsencode(case.top)
              + b"/folder \xfe\xc3\xa9 \xe2\x82\xac/in\ttab", 13)
        os.mkdir(case.top + "/" + "n" * 255)
        write(case.top + "/" + "n" * 255 + "/" + "m" * 255, 15)


    with Case(odd_things) as c:
        c.right("links, hard links, a pipe and odd names count as in the app")
        write(os.fsencode(c.top) + b"/not \xff utf-8", 70)
        write("new\nline", 90)
        write(b"folder \xfe\xc3\xa9 \xe2\x82\xac/in\ttab", 130)
        write("n" * 255 + "/" + "m" * 255, 150)
        c.right("...and changes to files with odd names arrive")
        check("...and a folder with an odd name can be asked for",
              c.ask("total", c.top + "/" + os.fsdecode(
                  b"folder \xfe\xc3\xa9 \xe2\x82\xac")).get("bytes"), 130)
        os.truncate("a/file", 3 << 40)
        c.right("a file of 3 TB (sparse)")
        os.truncate("a/file", 0)
        c.right("...and empty again")


def files():
    print("files")
    with Case() as c:
        write("a/new", 10)
        grow("a/file", 5)
        os.truncate("b/file", 33)
        os.unlink("a/deep/file")
        c.right("create, append, truncate, delete")
        with open("a/log", "ab", buffering=0) as f:
            for _ in range(1000):
                f.write(b"line\n")
        c.right("a file written to 1000 times")
        os.rename("a/new", "b/new")
        os.rename("b/file", "a/file")
        c.right("a file moved, and one moved over another")
        exchange("a/log", "b/new")
        c.right("two files swapped: the last event says \"moved away\"")
        fd = os.open("a/other", os.O_CREAT | os.O_RDWR)
        os.posix_fallocate(fd, 0, 5000)
        c.right("fallocate")
        os.unlink("a/other")
        os.write(fd, b"x" * 100000)
        c.right("a deleted file that is still written to")
        os.close(fd)


def many_files_in_one():
    print("a folder with many files")

    def many_files(case):
        os.mkdir(case.top + "/many")
        for number in range(5000):
            write("%s/many/file%d" % (case.top, number), number % 50)

    with Case(many_files) as c:
        c.right("5000 files")
        pick = random.Random(4)
        for turn in range(4):
            with c.stopped():
                for _ in range(400):
                    name = "many/file%d" % pick.randrange(7000)
                    what = pick.randrange(4)
                    if what == 0 and os.path.exists(name):
                        os.unlink(name)
                    elif what == 1 and os.path.exists(name):
                        os.rename(name, "many/file%d" % pick.randrange(7000))
                    else:
                        grow(name, pick.randrange(100))
            c.right("...400 changes to them at once, %d" % (turn + 1))
        for number in range(30):
            grow("many/file7", 10)
            time.sleep(0.01)
        c.right("...one of them growing")
        grow("many/file9", 12345)
        c.settle()
        exchange("many/file9", "a")
        c.right("...one of them swapped with a folder")
        exchange("many/file9", "a")
        c.right("...and back")
        os.rename("many", "b/many")
        grow("b/many/file8", 1)
        c.right("...the folder moved")
        with c.stopped():
            for name in os.listdir("b/many")[:4900]:
                os.unlink("b/many/" + name)
        c.right("...nearly all deleted")


def folders():
    print("folders")
    with Case() as c:
        os.makedirs("n/e/w")
        write("n/one", 1)
        write("n/e/two", 22)
        write("n/e/w/three", 333)
        c.right("created and filled before its watch exists")
        with c.stopped():
            os.mkdir("quick")
            write("quick/file", 50)
            os.rename("quick", "b/slow")
            write("b/slow/file2", 60)
        c.right("...and renamed as well")
        os.rename("a", "b/a")
        write("b/a/deep/er/late", 7)
        c.right("a tree moved, and then written to")
        before = c.tracker.kernel_watches()
        os.rename("b/a", c.out + "/a")
        c.right("a tree moved out")
        time.sleep(2)
        c.settle()
        check("...and its watches were given back",
              before - c.tracker.kernel_watches(), 3)
        write(c.out + "/a/unseen", 1234)
        os.rename(c.out + "/a", "back")
        write("back/deep/seen", 4321)
        c.right("moved in again, with changes made outside")
        with c.stopped():
            os.rename("b", c.out + "/b")
            write(c.out + "/b/unseen", 1234)
            os.rename(c.out + "/b", "a")
        c.right("out, changed and in again, all before it looks")
        os.rename("back", c.out + "/a")
        time.sleep(0.3)
        write(c.out + "/a/deep/seen", 99)
        os.rename(c.out + "/a", "back")
        c.right("out and in again shortly afterwards")

    with Case() as c:
        for turn in range(3):
            with c.stopped():
                for size in (11, 22, 33 + turn):
                    shutil.rmtree("a", ignore_errors=True)
                    os.makedirs("a/deep")
                    write("a/deep/file", size)
        c.right("deleted and made again under the same name")
        with c.stopped():
            # While the events are unread, a/ is somewhere else and another folder
            # has its name.  Looking by path alone would find the wrong file.
            write("a/deep/file", 500)
            os.rename("a", "b/was-a")
            os.makedirs("a/deep")
            write("a/deep/file", 7)
        c.right("another folder took the name before it looked")
        with c.stopped():
            os.rename("a", "x")
            os.rename("b", "a")
            os.rename("x", "b")
            grow("a/file", 5)
            grow("b/deep/file", 50)
        c.right("three renames that swap two folders")
        exchange("a", "b")
        c.right("...swapped at once")
        exchange("a", "b/file")
        c.right("a folder and a file swapped")
        os.makedirs("p/q")
        write("p/q/r", 5)
        c.settle()
        with c.stopped():
            os.rename("p/q", "q")
            os.rename("p", "q/p")
            grow("q/r", 6)
        c.right("what was below is now above")
        check("it holds as many watches as folders", c.tracker.kernel_watches(),
              len(scan(c.top)))


    def many_folders(case):
        for number in range(3000):
            os.makedirs("%s/wide/%d" % (case.top, number))
        write(case.top + "/wide/7/file", 77)


    with Case(many_folders) as c:
        c.right("a folder with 3000 folders in it")
        began = time.monotonic()
        with c.stopped():
            for number in range(0, 3000, 2):
                os.rename("wide/%d" % number, "b/%d" % number)
            for number in range(1, 3000, 4):
                os.rmdir("wide/%d" % number) if number != 7 else None
        c.right("...half of them moved, a quarter deleted")
        check("...in less than 3 seconds", time.monotonic() - began < 3)


def lost_events():
    print("lost events")
    with Case() as c:
        with open("/proc/sys/fs/inotify/max_queued_events") as source:
            limit = int(source.read())
        for turn in (1, 2):
            with c.stopped():
                for number in range(limit // 2 + 1000):
                    os.close(os.open("a/%d" % number, os.O_CREAT | os.O_WRONLY))
                    os.unlink("a/%d" % number)
                write("b/after", 12345 * turn)          # nobody hears of these
                write("a/lost", 54321 * turn)
                if turn == 1:
                    os.rename("a/deep", "b/deep")
                    shutil.rmtree("b/deep/er")
                else:
                    os.rename("b/deep", "deep")
                os.makedirs("c%d/d" % turn)
                write("c%d/d/file" % turn, 99)
            c.right("a real overflow of %d events, %d" % (limit, turn))
            check("...which it noticed", c.ask("status")["overflows"] >= turn)


def too_few_watches():
    print("too few watches")
    with Case(None, "--max-watches", 3, "--recheck", 0.5) as c:
        check("3 of 5 folders are followed, those at the top",
              [c.ask("status")[key] for key in ("watches", "not followed")],
              [3, 2])
        check("...by the kernel's count as well", c.tracker.kernel_watches(), 3)
        check("the folders above them say so",
              [c.status(name) for name in ("", "a", "a/deep/er", "b")],
              ["not followed", "not followed", "not followed", "exact"])
        write("a/deep/er/file", 5000)
        time.sleep(1.5)
        c.right("a change in one is found at the next re-check")
        os.rename("a/deep", "deep")
        time.sleep(1.5)
        c.right("one that is not followed is moved")
        shutil.rmtree("b")
        time.sleep(1.5)
        c.right("a watch that is free again goes to one that has none")
        check("...", c.ask("status")["not followed"], 1)


def what_may_not_be_read():
    if os.getuid():
        print("what may not be read")

        def closed(case):
            os.chmod(case.top + "/a/deep", 0)

        with Case(closed) as c:
            c.right("an unreadable folder makes the ones above it partial")
            check("...", [c.status(), c.status("b")], ["partial", "exact"])
            os.chmod("a/deep", 0o755)
            c.right("...until it can be read")
            write("a/deep/er/file", 777)
            c.right("...and is followed")
            os.chmod("a", 0o400)
            c.right("names can be listed, but nothing looked at")
            os.chmod("a", 0o755)
            c.right("...and again")
            for pause in (0, 0.15):
                for mode in (0, 0o755, 0, 0o755, 0o400, 0o755):
                    os.chmod("a", mode)
                    time.sleep(pause)
                write("a/deep/er/file", 7)
                c.right("closed and opened a few times")
            pick = random.Random(1)
            good = 0
            for turn in range(20):
                for number in range(40):
                    os.mkdir("a/%d-%d" % (turn, number))
                    os.chmod("a", pick.choice((0, 0o400)))
                    time.sleep(pick.choice((0, 0, 0.0003, 0.001)))
                    os.chmod("a", 0o755)
                c.settle()
                good += set(c.ask("totals", c.top)["totals"]) == set(
                    scan(c.top))
            check("...while folders are made in it, 20 times", good, 20)
            with c.stopped():
                os.rename("a/deep", "b/deep")
                os.chmod("b/deep", 0o400)
            c.right("moved and closed in one go")
            os.chmod("b/deep", 0o300)       # moving it takes the right to write
            c.settle()
            os.rename("b/deep", c.out + "/deep")
            time.sleep(0.2)
            os.chmod(c.out + "/deep", 0o755)
            os.rename(c.out + "/deep", "a/deep")
            c.right("moved out, opened there and moved in")
            os.chmod(".", 0)
            c.settle()
            check("the top folder itself closed", c.status(), "partial")
            os.chmod(c.top, 0o755)
            c.right("...and opened")
    else:
        print("SKIP: what may not be read, because root can read everything")


def other_disks_and_lost_ground():
    print("other disks and lost ground")
    with open("/proc/self/mountinfo") as source:
        mounts = sorted({line.split()[4] for line in source
                        if os.path.dirname(line.split()[4]) == "/dev"})
    if mounts:
        t = Tracker("/dev")
        t.settle()
        check("stops at %s, and says so" % ", ".join(mounts),
              sorted(t.ask("total", "/dev")["other disks"]), mounts)
        t.close()
    else:
        print("SKIP: nothing is mounted below /dev")

    with Case() as c:
        os.rename(c.top, c.out + "/home")
        time.sleep(0.5)
        check("the top folder moved away: an error, not a wrong total",
              "error" in c.ask("total", c.top))
        time.sleep(1.5)
        check("...and no watches are left", c.tracker.kernel_watches(), 0)
        os.rename(c.out + "/home", c.top)
        write(c.top + "/a/file", 17)
        time.sleep(6)
        c.right("...and came back")
        shutil.rmtree(c.top)
        os.makedirs(c.top + "/new")
        write(c.top + "/new/file", 18)
        time.sleep(6)
        c.right("...deleted, and made again")


def hard_links():
    print("hard links")
    with Case() as c:
        os.link("a/file", "b/other")
        c.settle()
        grow("b/other", 900)
        c.right("a write through one name shows at the other")
        with c.stopped():
            os.link("b/file", "a/deep/linked")
            grow("a/deep/linked", 70)
        c.right("a link made and written through before it looks")
        os.link("a/deep/file", "temporary")
        c.settle()
        with c.stopped():
            grow("temporary", 900)
            os.unlink("temporary")
        c.right("written through a name that is then deleted")
        for name in ("x", "y", "z"):
            os.link("a/file", "a/deep/er/" + name)
        c.settle()
        os.rename("a/deep/er", "er")
        os.truncate("er/y", 5)
        c.right("five names, one of them truncated after a move")
        os.unlink("er/x")
        os.unlink("a/file")
        grow("b/other", 1)
        c.right("...three left")

    def in_other_folders(case):
        os.mkdir(case.top + "/keep")
        for number in range(6):
            folder = "%s/l%d/deep" % (case.top, number)
            os.makedirs(folder)
            write("%s/keep/%d" % (case.top, number), 10)
            os.link("%s/keep/%d" % (case.top, number), folder + "/link")

    with Case(in_other_folders) as c:
        # Nothing is reported for the name in "keep", and the name that was
        # used cannot be looked at any more.
        with c.stopped():
            grow("l0/deep/link", 100)
            shutil.rmtree("l0")
        c.right("written through a name whose folder is then deleted")
        with c.stopped():
            grow("l1/deep/link", 200)
            os.rename("l1", c.out + "/l1")
        c.right("...or moved out of the followed folder")
        with c.stopped():
            grow("l2/deep/link", 300)
            os.rename("l2/deep/link", "l3/deep/other")
            grow("l3/deep/other", 400)
            os.unlink("l3/deep/other")
        c.right("...or moved, written to again there, and deleted")
        if os.getuid():
            with c.stopped():
                grow("l4/deep/link", 500)
                os.chmod("l4/deep", 0)
            c.right("...or closed to us")
            with c.stopped():
                grow("l5/deep/link", 600)
                os.chmod("l5", 0)
            c.right("...or in one that is closed to us")

    def many_links(case):
        os.mkdir(case.top + "/store")
        for number in range(2000):
            write("%s/store/%d" % (case.top, number), number)
            if number % 2:
                os.link("%s/store/%d" % (case.top, number),
                        "%s/a/%d" % (case.top, number))


    with Case(many_links) as c:
        c.right("a store of 2000 files, half of them linked")
        for number in range(0, 2000, 2):
            os.link("store/%d" % number, "b/%d" % number)
        c.right("...the other half linked")
        for number in range(0, 2000, 100):
            grow("b/%d" % number, 1000)
            grow("a/%d" % (number + 1), 1000)
        c.right("...some written to under their second name")
        shutil.rmtree("store")
        c.right("...the store deleted")
        for number in range(0, 2000, 100):
            os.link("b/%d" % number, "a/again%d" % number)
            grow("a/again%d" % number, 7)
        c.right("...and those that are left linked again")


def at_random():
    print("at random")


    def disorder(top, out, seed, count):
        """A little of everything.  measure.py correctness does a lot of it."""
        pick = random.Random(seed)

        def name():
            return pick.choice("abcdefgh") + str(pick.randrange(9))

        def folder():
            found = [path for path, _dirs, _files in os.walk(top)]
            return pick.choice(found)

        def file():
            return pick.choice([os.path.join(path, name) for path, _d, files in
                                os.walk(top) for name in files])
        for _ in range(count):
            try:
                what = pick.randrange(12)
                if what < 3:
                    grow(folder() + "/" + name(), pick.randrange(3000))
                elif what < 5:
                    os.makedirs(folder() + "/" + name() + "/" + name())
                elif what == 5:
                    os.rename(file(), folder() + "/" + name())
                elif what == 6:
                    os.rename(folder(), folder() + "/" + name())
                elif what == 7:
                    os.unlink(file())
                elif what == 8:
                    path = folder()
                    if path != top and pick.random() < 0.3:
                        shutil.rmtree(path)
                elif what == 9:
                    exchange(folder(), folder())
                elif what == 10:
                    os.truncate(file(), pick.randrange(9999))
                elif os.listdir(out) and pick.random() < 0.7:
                    os.rename(out + "/" + os.listdir(out)[0],
                              folder() + "/" + name())
                else:
                    path = folder()
                    if path != top:
                        os.rename(path, out + "/" + name())
            except (OSError, IndexError):
                pass


    for seed in range(1, 4):
        with Case() as c:
            def right_now():
                c.settle()
                rows = c.ask("totals", c.top).get("totals", {})
                return {path: (row[0], bool(row[1]))
                        for path, row in rows.items()} == scan(c.top)
            good = 0
            for turn in range(25):
                if turn % 2:
                    with c.stopped():
                        disorder(c.top, c.out, seed * 100 + turn, 40)
                else:
                    disorder(c.top, c.out, seed * 100 + turn, 40)
                good += right_now()
            check("25 times 40 changes, seed %d" % seed, good, 25)
            time.sleep(1.5)
            check("...and one watch for each folder", c.tracker.kernel_watches(),
                  len(scan(c.top)))


def asking():
    print("asking")
    box = os.path.realpath(tempfile.mkdtemp(prefix="tracker-test-"))
    os.makedirs(box + "/home/folder")
    write(box + "/home/folder/file", 123)
    where = box + "/socket"
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(where)
    stale.close()                         # as a crash would leave it
    command = COMMAND + [box + "/home", "--socket", where]
    process = subprocess.Popen(command)


    def once(request):
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(where)
            client.sendall(request if isinstance(request, bytes)
                           else json.dumps(request).encode() + b"\n")
            return json.loads(client.makefile("rb").readline())


    for _ in range(400):
        try:
            if not once({"ask": "status"})["catching up"]:
                break
        except OSError:
            pass
        time.sleep(0.01)
    check("a socket left by a crash does not matter, and it is private",
          stat.S_IMODE(os.stat(where).st_mode), 0o600)
    answer = once({"ask": "total", "path": box + "/home/folder"})
    check("a total", (answer["bytes"], answer["status"], answer["path"]),
          (123, "exact", box + "/home/folder"))
    check("spaces and escapes in a request", once(
        b' { "path" : "' + "".join("\\u%04x" % ord(char) for char in
                                   box + "/home/folder").encode()
        + b'" , "x": [1, {"ask": "status"}, null, -2.5e3], "ask":"total" } \n')
          .get("bytes"), 123)
    check("nonsense gets an error", ["error" in once(request) for request in (
        [], {}, {"ask": "stop"}, {"ask": "total"}, {"ask": "total", "path": 5},
        {"ask": "total", "path": "/etc"}, {"ask": "total", "path": "folder"},
        {"ask": "total", "path": box + "/home/folder/file"},
        {"ask": "total", "path": box + "/home/none"},
        {"ask": "total", "path": box + "/home/folder\0x"},
        b"\n", b"{\n", b'{"ask":"total","path":"\\u12\n', b"\xff\xfe\n",
        b'{"ask":"total","path":"' + b"/a" * 9000 + b'"}\n',
        b"[" * 30000 + b"\n")], [True] * 16)
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(where)
        client.sendall(b"not json\n" + json.dumps({"ask": "status"}).encode()
                       + b"\n" + b'{"ask": "sta')
        lines = client.makefile("rb")
        first, second = lines.readline(), lines.readline()
        time.sleep(0.05)
        client.sendall(b'tus"}\n')
        check("...and the connection goes on", ["error" in json.loads(first),
              "watches" in json.loads(second),
              "watches" in json.loads(lines.readline())], [True] * 3)
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(where)
        client.settimeout(5)
        try:
            for _ in range(100):
                client.sendall(b"x" * 10000)
            gone = client.recv(1) == b""
        except (BrokenPipeError, ConnectionResetError):
            gone = True
        except socket.timeout:
            gone = False
        check("a request without an end is cut off", gone)
    silent = [socket.socket(socket.AF_UNIX) for _ in range(20)]
    for client in silent:
        client.connect(where)
        client.sendall(b'{"ask": "totals", "path": "/')
    check("20 silent clients do not keep it from answering",
          once({"ask": "total", "path": box + "/home"}).get("bytes"), 123)
    for client in silent:
        client.close()
    boasts, size = 0, 123
    question = json.dumps({"ask": "total", "path": box + "/home/folder"}) + "\n"
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(where)             # one connection: a new one takes the
        lines = client.makefile("rb")     # tracker a round, in which it catches up
        for number in range(150):
            time.sleep(number % 15 / 1000)          # at every point of its rest
            write(box + "/home/folder/file", 10, "ab")
            size += 10
            client.sendall(question.encode())
            answer = json.loads(lines.readline())
            boasts += answer["status"] == "exact" and answer["bytes"] != size
    check("asked right after a change, an old total is never called exact",
          boasts, 0)
    time.sleep(0.5)


    def spent():
        with open("/proc/%d/schedstat" % process.pid) as source:
            return int(source.read().split()[0])


    before = spent()
    time.sleep(3)
    check("with nothing to do, it does nothing", spent() - before, 0)
    for request in ({"ask": "status"}, {"ask": "total", "path": box + "/home"}):
        out = subprocess.run(COMMAND + ["--socket", where] + (
            ["--status"] if request["ask"] == "status"
            else ["--ask", box + "/home"]), capture_output=True, text=True)
        check("the command line can ask as well", "catching up" in json.loads(
            out.stdout) or json.loads(out.stdout).get("bytes") == size)
    second = subprocess.run(command, capture_output=True, text=True)
    check("a second one does not start",
          (second.returncode != 0, "already running" in second.stderr),
          (True, True))
    process.terminate()
    process.wait()
    check("the socket is removed at the end", os.path.exists(where), False)
    shutil.rmtree(box)


GROUPS = (counting, files, many_files_in_one, folders,
          lost_events, too_few_watches, what_may_not_be_read, other_disks_and_lost_ground,
          hard_links, at_random, asking)


def main():
    """Each group in a process of its own, all at the same time."""
    only = os.environ.get("ONLY")           # the name of one group, to debug
    running = []
    for group in GROUPS:
        if only and group.__name__ != only:
            continue
        output = tempfile.TemporaryFile("w+")
        pid = os.fork()
        if not pid:
            os.dup2(output.fileno(), 1)
            os.dup2(output.fileno(), 2)
            try:
                group()
            except BaseException:
                fails.append("%s stopped early" % group.__name__)
                traceback.print_exc()
            for line in fails:
                print("FAILED:", line)
            print("%d passed, %d failed" % (passed, len(fails)), flush=True)
            os._exit(bool(fails))
        running.append((pid, output))
    good = bad = 0
    for pid, output in running:
        os.waitpid(pid, 0)
        output.seek(0)
        text = output.read()
        print(text.rsplit("\n", 2)[0])
        count = re.search(r"(\d+) passed, (\d+) failed\n$", text)
        good += int(count.group(1)) if count else 0
        bad += int(count.group(2)) if count else 1
    print("\n%d passed, %d failed" % (good, bad))
    sys.exit(bool(bad))


if __name__ == "__main__":
    main()
