#!/usr/bin/env python3
"""Several drives, really mounted: does the tracker add them up correctly?

    sudo python3 tracker/test_drives.py ./show-folder-size-tracker [GROUP...]

Has to be root, to mount.  It works in a mount namespace of its own, so nothing
that it mounts can be seen from outside, or stays.  The drives are files with a
file system in them.  The tracker itself runs as an ordinary user.

What is right is decided by the app's own directory_size(), which goes into
every drive that is mounted below a folder.
"""

import errno
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(ROOT, "tests"),
                os.path.join(ROOT, "prototype", "home-tracker")]
USER = int(os.environ.get("SUDO_UID") or 65534)
passed, failed = 0, []


def check(label, got, want=True):
    global passed
    if got == want:
        passed += 1
        print("  %-66s PASS" % label, flush=True)
    else:
        failed.append(label)
        print("  %-66s FAIL\n    got  %.400r\n    want %.400r"
              % (label, got, want), flush=True)


def write(path, size, mode="wb"):
    with open(path, mode) as out:
        out.write(b"x" * size)


def run(*words):
    subprocess.run(words, check=True, stdout=subprocess.DEVNULL)


class Drive:
    """A file system in a file."""

    def __init__(self, box, name, kind, megabytes=400):
        self.image = "%s/%s.img" % (box, name)
        with open(self.image, "wb") as out:
            out.truncate(megabytes << 20)
        run("mkfs." + kind, "-q", self.image)

    def mount(self, where):
        os.makedirs(where, exist_ok=True)
        run("mount", "-o", "loop", self.image, where)
        os.chown(where, USER, USER)
        self.where = where

    def unmount(self):
        """None, or why not."""
        done = subprocess.run(["umount", self.where], capture_output=True,
                              text=True)
        return done.stderr.strip() if done.returncode else None


class Tracker:
    def __init__(self, box, program, *named):
        self.where = box + "/socket"
        self.process = subprocess.Popen(
            [program, "--drives", *named, "--socket", self.where],
            user=USER, group=USER, extra_groups=[], cwd="/")
        self.client = self.connect()
        self.watcher = None

    def connect(self):
        stop = time.monotonic() + 20
        while True:
            client = socket.socket(socket.AF_UNIX)
            try:
                client.connect(self.where)
                break
            except OSError:
                client.close()
                if time.monotonic() > stop or self.process.poll() is not None:
                    raise SystemExit("it did not start")
                time.sleep(0.01)
        client.settimeout(30)
        return client, client.makefile("rb")

    def ask(self, what, path=None):
        client, lines = self.client
        client.sendall(json.dumps({"ask": what, "path": path}).encode()
                       + b"\n")
        return json.loads(lines.readline())

    def drive(self, path):
        for one in self.ask("status")["drives"]:
            if one["path"] == path:
                return one
        return None

    def ready(self, *paths, most=60):
        """Until these drives have been read, and nothing is left to do."""
        stop = time.monotonic() + most
        while time.monotonic() < stop:
            known = {one["path"]: one for one in self.ask("status")["drives"]}
            if all(path in known and not known[path]["scanning"]
                   for path in paths):
                return True
            time.sleep(0.02)
        failed.append("not ready: %s" % (paths,))
        print("  not ready: %s\n  %s" % (paths, json.dumps(known)))
        return False

    def children(self):
        with open("/proc/%d/task/%d/children" % (
                self.process.pid, self.process.pid)) as source:
            return [int(word) for word in source.read().split()]

    def close(self):
        self.process.terminate()
        self.process.wait()


def every_folder(top):
    yield top
    for path, dirs, _files in os.walk(top):
        for name in dirs:
            if not os.path.islink(path + "/" + name):
                yield path + "/" + name


class Case:
    def __init__(self, program, app):
        self.program, self.app = program, app
        self.box = os.path.realpath(tempfile.mkdtemp(prefix="drives-",
                                                     dir="/var/tmp"))
        os.chmod(self.box, 0o755)
        os.chown(self.box, USER, USER)
        self.home, self.mnt = self.box + "/home", self.box + "/mnt"
        for name in ("home/a/b", "home/data", "home/kept", "home/again",
                     "home/ram", "mnt/two", "elsewhere/x"):
            os.makedirs(self.box + "/" + name)
        write(self.home + "/a/b/f", 1000)
        write(self.home + "/f", 1)
        write(self.box + "/elsewhere/x/f", 20)
        self.one = Drive(self.box, "one", "ext4")
        self.two = Drive(self.box, "two", "ext4")
        self.xfs = Drive(self.box, "xfs", "xfs")
        self.btrfs = Drive(self.box, "btrfs", "btrfs")

    def start(self):
        self.tracker = Tracker(self.box, self.program, self.home)
        self.ask = self.tracker.ask

    def total(self, path):
        """As the extension will do it: measure what the tracker leaves out."""
        answer = self.ask("total", path)
        if answer.get("status") not in ("exact", "partial"):
            return answer.get("status", "error")
        return answer["bytes"] + sum(
            max(self.app.directory_size(other)[0], 0)
            for other in answer["other disks"])

    def wrong(self, *tops, most=8):
        """The folders whose totals are not right, even after waiting."""
        stop = time.monotonic() + most
        while True:
            wrong = {}
            for top in tops:
                left = tuple(path + "/" for path in
                             self.ask("total", top).get("other disks", ()))
                for path in every_folder(top):
                    if path.startswith(left):
                        # Not followed, which is fine as long as it says so.
                        if "error" not in self.ask("total", path):
                            wrong[path] = "should not be known"
                        continue
                    got, want = self.total(path), self.app.directory_size(
                        path)[0]
                    if got != want:
                        wrong[path[len(self.box):]] = (got, want)
            if not wrong or time.monotonic() > stop:
                return wrong
            time.sleep(0.05)

    def close(self):
        self.tracker.close()


def adding_up(c):
    print("adding up")
    c.one.mount(c.home + "/data")
    c.two.mount(c.mnt + "/two")
    for top in (c.home + "/data", c.mnt + "/two"):
        for number in range(3):
            os.makedirs("%s/d%d/e" % (top, number))
            write("%s/d%d/e/f" % (top, number), 10 ** number)
    c.xfs.mount(c.mnt + "/two/deeper")
    write(c.mnt + "/two/deeper/f", 5555)
    run("mount", "--bind", c.home + "/a", c.home + "/again")
    run("mount", "--bind", c.box + "/elsewhere", c.home + "/kept")
    run("mount", "-t", "tmpfs", "tmpfs", c.home + "/ram")
    write(c.home + "/ram/f", 77)
    check("two drives have files with the same number",
          os.stat(c.home + "/data/d1/e/f").st_ino,
          os.stat(c.mnt + "/two/d1/e/f").st_ino)
    c.start()
    began = time.monotonic()
    c.tracker.ready(c.home, c.home + "/data")
    print("    the home folder and a drive in it took %.2f s"
          % (time.monotonic() - began))
    check("the home folder can be asked about before all drives are read",
          c.ask("total", c.home + "/a")["status"], "exact")
    c.tracker.ready(c.home, c.home + "/data", c.mnt + "/two",
                    c.mnt + "/two/deeper", "/")
    check("each folder, with the drives in it", c.wrong(c.home, c.mnt), {})
    check("what is mounted twice or is no drive is named, for others to do",
          sorted(c.ask("total", c.home)["other disks"]),
          [c.home + "/again", c.home + "/ram"])
    check("...but what is shown in the home folder from elsewhere is followed",
          c.tracker.drive(c.home + "/kept") is not None)
    check("a drive in a drive is not named: it has been added",
          c.ask("total", c.mnt)["other disks"], [])
    again = c.box + "/a"                    # a shorter path than the other one
    os.mkdir(again)
    run("mount", "--bind", c.home + "/data", again)
    time.sleep(0.5)
    write(c.home + "/data/twice", 8)
    check("mounted a second time outside: the one in the home folder counts",
          (c.wrong(c.home, c.mnt, c.box), c.ask("total", c.box)["other disks"]
           .count(again)), ({}, 1))
    run("umount", again)
    check("a folder in what is left out is not known",
          "error" in c.ask("total", c.home + "/again/b"))


def changes(c):
    print("changes")
    for number, top in enumerate((c.home, c.home + "/data", c.mnt + "/two",
                                  c.mnt + "/two/deeper")):
        os.makedirs(top + "/new/n")
        write(top + "/new/n/f", 100 + number)
    check("on all of them at once", c.wrong(c.home, c.mnt), {})
    # The same number on both drives, and two names on one of them.
    first, second = c.home + "/data/d1/e/f", c.mnt + "/two/d1/e/f"
    os.link(second, c.mnt + "/two/d2/link")
    time.sleep(0.3)
    write(c.mnt + "/two/d2/link", 3000)
    check("a second name, and the same number on another drive",
          c.wrong(c.home, c.mnt), {})
    write(first, 44)
    os.link(first, c.home + "/data/link")
    write(c.home + "/data/link", 4000, "ab")
    os.unlink(c.mnt + "/two/d2/link")
    check("...the other way round", c.wrong(c.home, c.mnt), {})

    client, lines = c.tracker.connect()
    rows = [c.home, c.home + "/data", c.mnt, c.mnt + "/two", c.box]
    for path in rows:
        client.sendall(json.dumps({"ask": "watch", "path": path}).encode()
                       + b"\n")
    shown = {}
    while len(shown) < len(rows):
        said = json.loads(lines.readline())
        shown[said["path"]] = said
    check("somebody who watches folders is told at once",
          {path: said["status"] for path, said in shown.items()},
          dict.fromkeys(rows, "live"))
    before = {path: said["bytes"] for path, said in shown.items()}
    began = time.monotonic()
    write(c.mnt + "/two/deeper/new/n/more", 12345)
    while shown[c.box]["bytes"] == before[c.box] \
            or shown[c.mnt]["bytes"] == before[c.mnt]:
        said = json.loads(lines.readline())
        shown[said["path"]] = said
    took = time.monotonic() - began
    check("a file two drives down changes the folders above, and only them",
          {path: said["bytes"] - before[path] for path, said in shown.items()},
          {c.home: 0, c.home + "/data": 0, c.mnt: 12345,
           c.mnt + "/two": 12345, c.box: 12345})
    print("    ...which took %.1f ms" % (took * 1000))
    client.settimeout(0.5)
    try:
        more = lines.readline()
    except TimeoutError:
        more = None
    check("...and nothing more is said", more, None)
    client.close()


def coming_and_going(c):
    print("coming and going")
    check("a drive nobody uses can be unmounted: XFS", c.xfs.unmount(), None)
    check("...and is gone from the totals", c.wrong(c.home, c.mnt), {})
    check("...and ext4", c.one.unmount(), None)
    write(c.home + "/data/below", 99)
    check("what was hidden by it is back", c.wrong(c.home, c.mnt), {})
    c.btrfs.mount(c.home + "/data")
    os.makedirs(c.home + "/data/x/y")
    write(c.home + "/data/x/y/f", 31)
    c.tracker.ready(c.home + "/data")
    check("another one in its place", c.wrong(c.home, c.mnt), {})
    run("btrfs", "subvolume", "create", c.home + "/data/x/sub")
    os.makedirs(c.home + "/data/x/sub/in")
    write(c.home + "/data/x/sub/in/f", 700)
    check("btrfs: a subvolume is made in it", c.wrong(c.home), {})
    run("btrfs", "subvolume", "snapshot", c.home + "/data/x/sub",
        c.home + "/data/snap")
    check("...and a snapshot of it", c.wrong(c.home), {})
    write(c.home + "/data/snap/in/f", 9000, "ab")
    write(c.home + "/data/x/sub/in/f", 1)
    check("...both change, though their files have the same numbers",
          c.wrong(c.home), {})
    os.link(c.home + "/data/snap/in/f", c.home + "/data/snap/second")
    time.sleep(0.2)
    write(c.home + "/data/snap/second", 5)
    check("...one of them through a second name", c.wrong(c.home), {})
    os.rename(c.home + "/data/x/sub", c.home + "/data/moved")
    check("...a subvolume is moved", c.wrong(c.home), {})
    run("btrfs", "subvolume", "delete", c.home + "/data/moved")
    check("...and deleted", c.wrong(c.home), {})
    check("btrfs can be unmounted", c.btrfs.unmount(), None)
    for turn in range(5):
        for drive in (c.one, c.xfs, c.btrfs):
            drive.mount(c.home + "/data")
            write(c.home + "/data/turn%d" % turn, turn)
            time.sleep(random.choice((0, 0, 0.05, 0.3)))
            while drive.unmount():
                time.sleep(0.02)
    c.one.mount(c.home + "/data")
    c.tracker.ready(c.home + "/data")
    check("three drives in turn, 15 times, then one stays",
          c.wrong(c.home, c.mnt), {})
    check("no process is left over", len(c.tracker.children()),
          len(c.ask("status")["drives"]))


def trouble(c):
    print("trouble")
    where = c.mnt + "/two"
    c.tracker.ready(where)
    os.kill(c.tracker.drive(where)["process"], signal.SIGKILL)
    time.sleep(0.1)
    check("a drive's process dies: its drive is named, for others to do",
          c.ask("total", c.mnt)["other disks"], [where])
    check("...and with that all is right",
          [c.total(path) for path in (c.home, c.mnt, c.box)],
          [c.app.directory_size(path)[0] for path in (c.home, c.mnt, c.box)])
    c.tracker.ready(where)
    check("...and it is started again", c.wrong(c.home, c.mnt), {})

    pid = c.tracker.drive(where)["process"]
    os.kill(pid, signal.SIGSTOP)
    slowest = 0
    for _ in range(20):
        write(c.home + "/a/b/f", random.randrange(9999))
        began = time.monotonic()
        answer = c.ask("total", c.home)
        slowest = max(slowest, time.monotonic() - began)
        if answer["bytes"] + sum(c.app.directory_size(path)[0] for path in
                                 answer["other disks"]) \
                != c.app.directory_size(c.home)[0]:
            failed.append("wrong while another drive hangs")
    check("a drive hangs: the home folder answers all the same", slowest < 0.1)
    print("    ...in %.1f ms at most" % (slowest * 1000))
    began = time.monotonic()
    answer = c.ask("total", where)
    check("...and who asks about that drive is told so after 2 seconds",
          (answer["scanning"], round(time.monotonic() - began)), (True, 2))
    os.kill(pid, signal.SIGCONT)
    check("...until it answers again", c.wrong(c.home, c.mnt), {})
    children = c.tracker.children()
    os.kill(c.tracker.process.pid, signal.SIGKILL)
    c.tracker.process.wait()
    time.sleep(0.3)
    left_over = []
    for pid in children:
        try:
            with open("/proc/%d/stat" % pid) as source:
                if source.read().rsplit(")", 1)[1].split()[0] != "Z":
                    left_over.append(pid)
        except OSError:
            pass
    check("if the one in front is killed, all of them end", left_over, [])
    c.start()
    c.tracker.ready(c.home)
    check("...and it can be started again", c.wrong(c.home), {})


def ejecting(c):
    print("ejecting while a drive is being read")
    big = Drive(c.box, "big", "ext4", 1500)
    where = c.mnt + "/big"
    big.mount(where)
    for one in range(300):
        os.makedirs("%s/%d" % (where, one))
        for two in range(100):
            os.mkdir("%s/%d/%d" % (where, one, two))
            write("%s/%d/%d/f" % (where, one, two), 1)
    big.unmount()
    shown = c.tracker.connect()         # as the column does, with it on screen
    for asked, told in ((False, False), (True, False), (True, True)):
        refused, turns = 0, 30
        shown[0].sendall(json.dumps({"ask": "watch" if asked else "forget",
                                     "path": where}).encode() + b"\n")
        for _ in range(turns):
            c.tracker.ready(c.home, "/")
            big.mount(where)
            time.sleep(random.uniform(0.02, 0.12))
            if told:
                c.ask("release", where)
            if big.unmount():
                refused += 1
                while big.unmount():
                    time.sleep(0.05)
        print("    refused %d of %d times%s%s" % (
            refused, turns, ", with somebody looking at it" if asked else "",
            ", having told the tracker" if told else ""))
        if not asked:
            check("a drive that nobody looks at is never held", refused, 0)
        if told:
            check("it lets go of a drive when told to", refused, 0)
    for end in shown[::-1]:
        end.close()
    big.mount(where)
    time.sleep(0.3)
    one = c.tracker.drive(where)
    check("one that nobody asked about waits, and has not been read",
          (one["waiting"], one["process"], one["scanning"]), (True, 0, False))
    c.ask("total", c.mnt)
    c.tracker.ready(c.home, "/", where)
    check("...until somebody asks about a folder that it is in",
          (c.wrong(c.mnt), c.tracker.drive(where)["waiting"]), ({}, False))
    c.ask("release", where)
    time.sleep(0.5)
    check("...and it waits again after it was let go",
          c.tracker.drive(where)["waiting"])
    check("...", c.ask("total", c.mnt)["other disks"], [where])
    big.unmount()
    check("...", c.wrong(c.mnt), {})


def at_random(c):
    print("at random, on four drives at once")
    import multiprocessing
    import measure
    tops = [c.home, c.home + "/data", c.mnt + "/two", c.mnt + "/two/deeper"]
    if not os.path.ismount(tops[3]):
        c.xfs.mount(tops[3])
    c.tracker.ready(*tops)
    places = []
    for top in tops:
        places.append((top + "/wild", top + "/tame"))
        os.makedirs(top + "/tame")
        measure.make_tree(top + "/wild", 100, 500, 3)
    compared, bad, seed = 0, {}, int(os.environ.get("SEED", "1"))
    stop = time.monotonic() + float(os.environ.get("SECONDS", "40"))
    bursts = 0
    while time.monotonic() < stop and not bad:
        counter = multiprocessing.Value("q", 0)
        workers = [multiprocessing.Process(
            target=measure.Disorder(top, out, seed + number, False).run,
            args=(time.monotonic() + 0.2, counter))
            for number, (top, out) in enumerate(places)]
        seed += 10
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        check_quietly = [worker.exitcode for worker in workers]
        if any(check_quietly):
            failed.append("a worker crashed")
            break
        if bursts % 8 == 7:             # and one drive goes away for a while
            while c.xfs.unmount():
                time.sleep(0.01)
            c.xfs.mount(tops[3])
        bad = c.wrong(c.home, c.mnt, most=15)
        compared += sum(1 for top in (c.home, c.mnt)
                        for _ in every_folder(top))
        bursts += 1
    check("nothing is wrong", bad, {})
    print("    %d bursts, %d totals" % (bursts, compared))


GROUPS = (adding_up, changes, coming_and_going, trouble, ejecting, at_random)


def main():
    if os.getuid():
        raise SystemExit("this has to mount things, so run it as root")
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    if os.environ.get("DRIVES_TEST") != "inside":
        os.environ["DRIVES_TEST"] = "inside"
        os.execvp("unshare", ["unshare", "--mount", "--propagation", "private",
                              sys.executable, *sys.argv])
    from nautilus_stub import load_extension
    app = load_extension()
    program = os.path.abspath(sys.argv[1])
    c = Case(program, app)
    try:
        for group in GROUPS:
            if len(sys.argv) < 3 or group.__name__ in sys.argv[2:] \
                    or group is adding_up:
                group(c)
        c.close()
    finally:
        # The namespace goes, and all that was mounted with it.  What is left
        # is in the box.
        subprocess.run("grep ' %s/' /proc/self/mounts | cut -d' ' -f2 | tac | "
                       "xargs -r -n1 umount -l" % c.box, shell=True)
        shutil.rmtree(c.box, ignore_errors=True)
    print("%d passed, %d failed%s" % (passed, len(failed), "".join(
        "\n  " + one for one in failed)))
    sys.exit(bool(failed))


if __name__ == "__main__":
    main()
