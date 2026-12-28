#!/usr/bin/env python3
"""Does the tracker survive the known races of inotify?

Each case prepares one race on purpose instead of hoping for it: the tracker
runs in this process, so nothing is read or looked at until the test says so.
measure.py correctness covers what nobody thought of.

After each case, every total is compared with a full scan by os.walk().  The
cases at the end are about what inotify does NOT tell: they pass if the total
is wrong in the way README.md says, so that nobody has to take it on trust.

Run as an ordinary user to include unreadable folders; root can read anything.

    python3 test_tracker.py
"""
import ctypes
import json
import mmap
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import tracker                                              # noqa: E402

fails = []
libc = ctypes.CDLL(None, use_errno=True)


def check(label, got, want=True):
    ok = got == want
    print("  %-66s %s" % (label, "PASS" if ok else "FAIL"))
    if not ok:
        fails.append("%s: wanted %r, got %r" % (label, want, got))


def write(path, size, mode="wb"):
    with open(path, mode) as f:
        f.write(b"x" * size)


def scan(top):
    """{directory: (bytes, partial)}, the slow and simple way."""
    totals = {}
    for path, dirs, files in os.walk(top, topdown=False,
                                     onerror=lambda error: None):
        size, partial = 0, not os.access(path, os.R_OK | os.X_OK)
        for name in dirs + files:
            try:
                info = os.lstat(os.path.join(path, name))
            except OSError:
                partial = True
                if name in dirs:
                    totals[os.path.join(path, name)] = (0, True)
                continue
            if stat.S_ISDIR(info.st_mode):
                # os.walk() leaves out a directory that it cannot list.
                below = totals.setdefault(os.path.join(path, name), (0, True))
                size, partial = size + below[0], partial or below[1]
            else:
                size += info.st_size
        totals[path] = (size, partial)
    return totals


class Case:
    """A tree, what is outside of it, and a tracker that has read it."""

    def __init__(self, prepare=None, **options):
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
        self.tracker = tracker.Tracker(self.top, **options)
        self.settle()

    def __enter__(self):
        os.chdir(self.top)
        return self

    def __exit__(self, *_):
        os.close(self.tracker.inotify)
        os.chdir("/")
        for path, dirs, _files in os.walk(self.box):
            for name in dirs:
                if not os.path.islink(os.path.join(path, name)):
                    os.chmod(os.path.join(path, name), 0o755)
        shutil.rmtree(self.box)

    def settle(self, most=8):
        """Run the tracker until it has nothing left to do."""
        stop = time.monotonic() + most
        while time.monotonic() < stop:
            self.tracker.due = 0
            rest = self.tracker.step()
            if not self.tracker.catching_up() and not self.tracker.limbo \
                    and self.tracker.rechecking is None:
                return
            time.sleep(min(rest or 0, 0.02))
        fails.append("did not settle")

    def right(self, label):
        self.settle()
        node, got, below = None, {}, [(self.tracker.root, self.top)]
        while below:
            node, path = below.pop()
            got[path] = (node.total, bool(node.bad))
            below += [(child, path + "/" + name)
                      for name, child in (node.dirs or {}).items()]
        check(label, got, scan(self.top))

    def events(self):
        """All unread events, one bytes object each, without acting on them."""
        time.sleep(0.01)
        try:
            data = os.read(self.tracker.inotify, 1 << 20)
        except BlockingIOError:
            return []
        found, offset = [], 0
        while offset < len(data):
            length = 16 + struct.unpack_from("iIII", data, offset)[3]
            found.append(data[offset:offset + length])
            offset += length
        return found

    def round(self):
        """One round of looking, with only the events taken so far."""
        real, self.tracker.drain = self.tracker.drain, lambda: None
        self.tracker.due = 0
        try:
            self.tracker.step()
        finally:
            self.tracker.drain = real

    def total(self, name=""):
        return self.tracker.find(os.path.join(self.top, name)).total


def exchange(first, second):
    if libc.syscall(316, -100, first.encode(), -100, second.encode(), 2):
        raise OSError(ctypes.get_errno(), "renameat2")


print("counting")


def odd_things(case):
    os.symlink("/etc", case.top + "/link-to-folder")
    os.symlink("nowhere", case.top + "/a/dangling")
    os.link(case.top + "/a/file", case.top + "/b/second-name")
    os.mkfifo(case.top + "/pipe")
    write(case.top.encode() + b"/not \xff utf-8", 7)
    write(case.top + "/new\nline", 9)
    os.mkdir(case.top + "/empty")


with Case(odd_things) as c:
    c.right("links, hard links, a pipe and odd names count as in the app")
    write(os.fsencode(c.top) + b"/not \xff utf-8", 70)
    write("new\nline", 90)
    c.right("...and changes to files with odd names arrive")

print("files")
with Case() as c:
    write("a/new", 10)
    write("a/file", 5, "ab")
    os.truncate("b/file", 33)
    os.unlink("a/deep/file")
    c.right("create, append, truncate, delete")
    before = c.tracker.stats["names looked at"]
    with open("a/log", "ab", buffering=0) as f:
        for _ in range(1000):
            f.write(b"line\n")
    c.right("a file written to 1000 times")
    check("...was looked at once", c.tracker.stats["names looked at"] - before,
          1)
    os.rename("a/new", "b/new")
    os.rename("b/file", "a/file")
    c.right("a file moved, and one moved over another")
    exchange("a/log", "b/new")
    c.right("two files swapped: the last event says \"moved away\"")
    fd = os.open("a/other", os.O_CREAT | os.O_RDWR)
    os.posix_fallocate(fd, 0, 5000)
    c.right("fallocate")
    os.sendfile(fd, os.open("a/log", os.O_RDONLY), 0, 9)
    os.copy_file_range(fd, fd, 1000, 0, 9000)
    c.right("sendfile and copy_file_range")
    os.unlink("a/other")
    os.write(fd, b"x" * 100000)
    c.right("a deleted file that is still written to")
    os.close(fd)

print("directories")
with Case() as c:
    os.makedirs("n/e/w")
    write("n/one", 1)
    write("n/e/two", 22)
    write("n/e/w/three", 333)
    c.right("created and filled before its watch exists")
    os.mkdir("quick")
    write("quick/file", 50)
    os.rename("quick", "b/slow")
    write("b/slow/file2", 60)
    c.right("...and renamed as well")

    before = c.tracker.stats.copy()
    os.rename("a", "b/a")
    write("b/a/deep/er/late", 7)
    c.right("a tree moved, and then written to")
    check("...its files were not read again",
          (c.tracker.stats["directories read"] - before["directories read"],
           c.tracker.stats["names looked at"] - before["names looked at"]),
          (0, 3))             # the name that left, the one that came, "late"

for order in ("in two reads", "in two reads, with a pause of 2 s",
              "the wrong way round"):
    with Case() as c:
        os.rename("a", "b/moved")
        parts = c.events()
        check("a rename is two events (and one from the directory itself)",
              len(parts), 3)
        if order.startswith("the wrong"):
            parts.reverse()
        c.tracker.take(parts[0])
        c.round()
        if "pause" in order:
            time.sleep(2)
            c.round()
        for part in parts[1:]:
            c.tracker.take(part)
        c.right("...%s" % order)

with Case() as c:
    before = len(c.tracker.by_wd)
    os.rename("a", c.out + "/a")
    c.right("a tree moved out")
    check("...and its watches were given back",
          before - len(c.tracker.by_wd), 3)
    write(c.out + "/a/unseen", 1234)
    os.rename(c.out + "/a", "back")
    write("back/deep/seen", 4321)
    c.right("moved in again, with changes made outside")
    os.rename("b", c.out + "/b")
    write(c.out + "/b/unseen", 1234)
    os.rename(c.out + "/b", "a")
    c.right("out, changed and in again, all before we look")

with Case() as c:
    os.rename("a", c.out + "/a")
    c.tracker.drain()
    c.round()                       # it is in limbo now, still watched
    write(c.out + "/a/deep/seen", 99)
    os.rename(c.out + "/a", "a")
    c.right("out and in again while it is still remembered")

with Case() as c:
    numbers = []
    for size in (11, 22, 33):
        shutil.rmtree("a")
        os.makedirs("a/deep")
        write("a/deep/file", size)
        numbers.append(os.stat("a").st_ino)
    c.right("deleted and made again under the same name, three times")
    print("    (inode numbers %s)" % numbers)
    old = c.tracker.find(c.top + "/a").wd
    os.rename("a/deep/file", "b/kept")
    shutil.rmtree("a")
    c.settle()
    check("its watch is gone", old in c.tracker.by_wd, False)
    c.tracker.take(struct.pack("iIII16s", old, tracker.IN_CREATE, 0, 16,
                               b"ghost"))
    c.right("a late event with the number of a watch that is gone")

with Case() as c:
    # While the events are unread, a/ is somewhere else and another directory
    # has its name.  Looking by path alone would find the wrong file.
    write("a/deep/file", 500)
    os.rename("a", "b/was-a")
    os.makedirs("a/deep")
    write("a/deep/file", 7)
    c.right("another directory took the name before we looked")
    check("...which was noticed", c.tracker.stats["stale paths"] > 0)

with Case() as c:
    exchange("a", "b")
    c.right("two directories swapped")
    exchange("a", "b/file")
    c.right("a directory and a file swapped")
    os.rename("a", "x") if os.path.isdir("a") else None
    os.makedirs("p/q")
    write("p/q/r", 5)
    c.settle()
    os.rename("p/q", "q")
    os.rename("p", "q/p")
    c.right("what was below is now above")

print("lost events")
with Case() as c:
    with open("/proc/sys/fs/inotify/max_queued_events") as source:
        limit = int(source.read())
    for number in range(limit // 2 + 1000):
        os.close(os.open("a/%d" % number, os.O_CREAT | os.O_WRONLY))
        os.unlink("a/%d" % number)
    write("b/after", 12345)                     # nobody hears of these
    write("a/deep/er/file", 54321)
    os.rename("a/deep", "b/deep")
    os.makedirs("c/d")
    write("c/d/file", 99)
    shutil.rmtree("b/deep/er")
    c.right("a real overflow of %d events" % limit)
    check("...happened once", c.tracker.stats["overflows"], 1)

OVERFLOW = struct.pack("iIII", -1, tracker.IN_Q_OVERFLOW, 0, 0)
with Case() as c:
    write("a/deep/er/lost", 1000)
    c.events()                                      # thrown away
    os.rename("a/deep", "b/deep")
    c.tracker.take(OVERFLOW)
    c.tracker.read_dir(c.tracker.to_read.popleft())
    write("b/deep/er/lost too", 2000)
    c.events()
    c.tracker.take(OVERFLOW)
    c.right("an overflow while recovering from one, with a move between")
    check("...two were counted", c.tracker.stats["overflows"], 2)

print("too few watches")
with Case(max_watches=3, recheck=0.5) as c:
    status = c.tracker.answer({"ask": "status"})
    check("3 of 5 directories are followed, those at the top",
          (status["watches"], sorted(status["some not followed"])),
          (3, [c.top + "/a/deep", c.top + "/a/deep/er"]))
    check("the folders above them say so",
          [c.tracker.answer({"ask": "total", "path": c.top + "/" + name})
           ["status"] for name in ("", "a", "a/deep/er", "b")],
          ["not followed", "not followed", "not followed", "exact"])
    write("a/deep/er/file", 5000)
    c.tracker.step()
    check("a change in one is not noticed at once", c.total("a/deep/er"), 100)
    time.sleep(0.6)
    c.right("...but at the next re-check")
    os.rename("a/deep", "deep")
    c.right("one that is not followed is moved")
    shutil.rmtree("b")
    time.sleep(0.6)
    c.settle()
    time.sleep(0.6)
    c.right("a watch that is free again goes to one that has none")
    check("...", c.tracker.answer({"ask": "status"})["not followed"], 1)

if os.getuid():
    print("what may not be read")

    def closed(case):
        os.chmod(case.top + "/a/deep", 0)

    with Case(closed) as c:
        c.right("an unreadable folder makes the ones above it partial")
        check("...", [c.tracker.answer({"ask": "total", "path": path})
                      ["status"] for path in (c.top, c.top + "/b")],
              ["partial", "exact"])
        os.chmod("a/deep", 0o755)
        c.right("...until it can be read")
        write("a/deep/er/file", 777)
        c.right("...and is followed")
        os.chmod("a", 0o400)
        c.right("names can be listed, but nothing looked at")
        os.chmod("a", 0o755)
        c.right("...and again")
        os.chmod("a", 0)
        c.tracker.drain()
        c.round()
        os.chmod("a", 0o755)
        os.chmod("a", 0)
        os.chmod("a", 0o755)
        write("a/deep/er/file", 7)
        c.right("closed and opened a few times")
        os.rename("a/deep", "b/deep")
        os.chmod("b/deep", 0o400)
        c.right("moved and closed in one go")
        os.chmod("b/deep", 0o300)       # moving it takes the right to write
        c.settle()
        os.rename("b/deep", c.out + "/deep")
        c.tracker.drain()
        c.round()
        os.chmod(c.out + "/deep", 0o755)
        os.rename(c.out + "/deep", "a/deep")
        c.right("moved out, opened there and moved in")
        os.chmod(".", 0)
        c.settle()
        check("the top folder itself closed", c.tracker.root.bad, 1)
        os.chmod(c.top, 0o755)
        c.right("...and opened")
else:
    print("SKIP: what may not be read, because root can read everything")

print("other disks and lost ground")
mounts = [point for point in tracker.read_mount_points()
          if point.startswith("/dev/")]
if mounts:
    t = tracker.Tracker("/dev")
    while t.sweeping is not None:
        t.step()
    answer = t.answer({"ask": "total", "path": "/dev"})
    known = [path for path in mounts if os.path.dirname(path) == "/dev"]
    check("stops at %s, and says so" % ", ".join(sorted(known)),
          sorted(answer["other disks"]), sorted(known))
    check("...and has no watch in there",
          any(node.parent and is_mount for node in t.by_wd.values()
              for is_mount in [node.state == tracker.MOUNT]), False)
    os.close(t.inotify)
else:
    print("SKIP: nothing is mounted below /dev")

with Case() as c:
    # As the kernel would send it.  Nothing is really unmounted here.
    wd = c.tracker.find(c.top + "/a").wd
    libc.inotify_rm_watch(c.tracker.inotify, wd)
    c.events()
    c.tracker.take(struct.pack("iIII", wd, tracker.IN_UNMOUNT, 0, 0)
                   + struct.pack("iIII", wd, tracker.IN_IGNORED, 0, 0))
    write("a/file", 4444)
    c.right("IN_UNMOUNT and IN_IGNORED (made up): it looks what is there")
    check("...and watches that", c.tracker.find(c.top + "/a").wd != wd)

    # Also made up: a disk is mounted on b/ and unmounted again.
    real = tracker.read_mount_points
    tracker.read_mount_points = lambda: real() | {c.top + "/b"}
    c.tracker.mounts_changed()
    c.settle()
    check("a new mount point (made up) no longer counts", c.total(), 4644)
    tracker.read_mount_points = real
    c.tracker.mounts_changed()
    c.right("...and counts again once it is gone")

tracker.ROOT_RETRY_S = 0.2
with Case() as c:
    os.rename(c.top, c.out + "/home")
    for _ in range(20):
        c.tracker.step()
        time.sleep(0.02)
    status = c.tracker.answer({"ask": "status"})
    check("the top folder moved away", (status["present"], status["watches"]),
          (False, 0))
    check("...and asking for it is an error, not a wrong total", "error" in
          c.tracker.answer({"ask": "total", "path": c.top}))
    os.rename(c.out + "/home", c.top)
    write(c.top + "/a/file", 17)
    time.sleep(0.3)
    c.right("...and came back")

print("hard links")
with Case() as c:
    os.link("a/file", "b/other")
    c.settle()
    write("b/other", 900, "ab")
    c.right("a write through one name shows at the other")
    os.link("a/deep/file", "temporary")
    c.settle()
    write("temporary", 900, "ab")
    os.unlink("temporary")
    c.right("...also if that name is deleted at once")

print("asking")
box = tempfile.mkdtemp(prefix="tracker-test-")
os.makedirs(box + "/home/folder")
write(box + "/home/folder/file", 123)
where = box + "/socket"
stale = socket.socket(socket.AF_UNIX)
stale.bind(where)
stale.close()                         # as a crash would leave it
command = [sys.executable, HERE + "/tracker.py", box + "/home",
           "--socket", where]
process = subprocess.Popen(command)
for _ in range(200):
    try:
        if not tracker.ask(where, {"ask": "status"})["catching up"]:
            break
    except OSError:
        pass
    time.sleep(0.02)
check("the socket is for its owner only",
      stat.S_IMODE(os.stat(where).st_mode), 0o600)
answer = tracker.ask(where, {"ask": "total", "path": box + "/home/folder"})
check("a total", (answer["bytes"], answer["status"]), (123, "exact"))
check("nonsense gets an error", ["error" in tracker.ask(where, request)
      for request in ([], {}, {"ask": "stop"}, {"ask": "total"},
                      {"ask": "total", "path": "/etc"},
                      {"ask": "total", "path": box + "/home/folder/file"},
                      {"ask": "total", "path": box + "/home/none"})],
      [True] * 7)
with socket.socket(socket.AF_UNIX) as client:
    client.connect(where)
    client.sendall(b"not json\n" + json.dumps({"ask": "status"}).encode()
                   + b"\n")
    lines = client.makefile("rb")
    check("...and the connection goes on", ["error" in json.loads(
        lines.readline()), "watches" in json.loads(lines.readline())],
        [True, True])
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
second = subprocess.run(command, capture_output=True, text=True)
check("a second one does not start", "already running" in second.stderr)
process.terminate()
process.wait()
check("the socket is removed at the end", os.path.exists(where), False)
shutil.rmtree(box)

print("what inotify does not tell (these pass if the total IS wrong)")
with Case(lambda case: write(case.out + "/twin", 10)) as c:
    os.link(c.out + "/twin", "a/twin")
    c.settle()
    write(c.out + "/twin", 1000, "ab")
    c.settle()
    check("a write through a name outside of the folder",
          (c.total("a"), scan(c.top)[c.top + "/a"][0]), (310, 1310))
    write("a/twin", 1, "ab")
    c.right("...is seen with the next write through the name inside")
with Case() as c:
    os.link("a/file", "brief")
    write("brief", 900, "ab")
    os.unlink("brief")
    c.settle()
    check("a link made, written through and deleted before we look",
          (c.total("a"), scan(c.top)[c.top + "/a"][0]), (300, 1200))
with Case() as c:
    os.link("a/file", "b/other")
    c.settle()
    with open("a/file", "ab", buffering=0) as f:
        os.unlink("a/file")
        c.settle()
        f.write(b"x" * 900)
        c.settle()
        check("a write after the name it was opened by was deleted",
              (c.total("b"), scan(c.top)[c.top + "/b"][0]), (200, 1100))
with Case() as c:
    write("a/mapped", 4096)
    c.settle()
    with open("a/mapped", "r+b") as f, mmap.mmap(f.fileno(), 4096) as view:
        view[:3] = b"abc"
        view.flush()
        check("a write to a mapped file sends nothing", c.events(), [])
    c.right("...but cannot change its size either")

print()
for line in fails:
    print("FAILED:", line)
print("%s" % ("FAILED" if fails else "all passed"))
sys.exit(bool(fails))
