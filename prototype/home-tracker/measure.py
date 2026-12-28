#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
measure.py -- the measurements in README.md, so that they can be repeated.

    measure.py correctness [--seeds 1-8] [--freeze] [--max-watches N]
    measure.py delay
    measure.py memory [--tree DIRECTORY] [--directories N --files N]
    measure.py processor
    measure.py start DIRECTORY...
    measure.py limit [--directories N --max-watches N]
    measure.py flood
    measure.py recovery [--directories N --files N]

Everything that writes does so in a new directory below --work, which it
removes again.  Directories named on the command line are only read.  The
tracker always runs as a process of its own, asked through its socket, as it
would be in use.  One result per line, as JSON.

What is right is decided by the app's own code: index_tree() from
show-folder-size-index, and directory_size() from show_folder_size.py for the
comparison of processor time.  That needs PyGObject.

--tracker PROGRAM measures another version of the tracker, in any language.
README.md says what it has to understand.
"""

import argparse
import ctypes
import importlib.machinery
import importlib.util
import json
import multiprocessing
import os
import random
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True          # leave the repository as it is
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [HERE, os.path.join(REPO, "tests")]

import tracker                          # noqa: E402

_libc = ctypes.CDLL(None, use_errno=True)
TRACKER = [sys.executable, os.path.join(HERE, "tracker.py")]


def load_index():
    from nautilus_stub import load_extension
    load_extension()
    loader = importlib.machinery.SourceFileLoader(
        "show_folder_size_index", os.path.join(REPO, "show-folder-size-index"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def say(**row):
    print(json.dumps(row), flush=True)


# --- the tracker as a process ------------------------------------------------

class Running:
    def __init__(self, root, *options):
        self.box = tempfile.mkdtemp(prefix="tracker-socket-")
        self.socket = os.path.join(self.box, "s")
        self.started = time.monotonic()
        self.process = subprocess.Popen(
            TRACKER + [root, "--socket", self.socket, *map(str, options)])
        self.client = None

    def __enter__(self):
        while not os.path.exists(self.socket):
            if self.process.poll() is not None:
                raise SystemExit("the tracker did not start")
            time.sleep(0.005)
        while self.client is None:
            try:
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.connect(self.socket)
                self.client = client
                self.reader = client.makefile("rb")
            except OSError:
                time.sleep(0.005)
        self.settle(120)
        self.start_seconds = time.monotonic() - self.started
        return self

    def __exit__(self, *_):
        self.client.close()
        self.process.terminate()
        self.process.wait()
        shutil.rmtree(self.box, ignore_errors=True)

    def ask(self, what, path=None):
        self.client.sendall(json.dumps(
            {"ask": what, "path": path}).encode() + b"\n")
        return json.loads(self.reader.readline())

    def settle(self, most=60):
        """Wait until it says that it has caught up.  The seconds it took."""
        began = time.monotonic()
        while self.ask("status")["catching up"]:
            if time.monotonic() - began > most:
                return None
            time.sleep(0.01)
        return time.monotonic() - began

    def recheck(self, times=2):
        """Wait until the folders without a watch were read again, twice, so
        that one of the two began after everything was quiet."""
        until = self.ask("status").get("re-checks", 0) + times
        began = time.monotonic()
        while self.ask("status").get("re-checks", 0) < until:
            if time.monotonic() - began > 90:
                raise SystemExit("no re-check came")
            time.sleep(0.1)
        return time.monotonic() - began

    def cpu(self):
        return cpu_seconds(self.process.pid)

    def kernel_watches(self):
        """How many the kernel holds for it, by its own account."""
        count, where = 0, "/proc/%d/fdinfo/" % self.process.pid
        for name in os.listdir(where):
            with open(where + name) as source:
                count += sum(line.startswith("inotify wd:")
                             for line in source)
        return count

    def pss(self):
        with open("/proc/%d/smaps_rollup" % self.process.pid) as source:
            for line in source:
                if line.startswith("Pss:"):
                    return int(line.split()[1]) * 1024


def cpu_seconds(pid):
    """Processor time of all threads, to the nanosecond."""
    total = 0
    for thread in os.listdir("/proc/%d/task" % pid):
        with open("/proc/%d/task/%s/schedstat" % (pid, thread)) as source:
            total += int(source.read().split()[0])
    return total / 1e9


# --- trees and disorder ------------------------------------------------------

def make_tree(top, directories, files, seed=1):
    """Empty (sparse) files of ordinary sizes in directories up to 8 deep."""
    pick = random.Random(seed)
    os.makedirs(top, exist_ok=True)
    made = [(top, 0)]
    while len(made) < directories:
        above, depth = pick.choice(made)
        if depth < 8:
            made.append(("%s/directory%d" % (above, len(made)), depth + 1))
            os.mkdir(made[-1][0])
    for number in range(files):
        path = "%s/file%d.dat" % (pick.choice(made)[0], number)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o644)
        os.ftruncate(fd, int(pick.lognormvariate(9, 2)))
        os.close(fd)


class Disorder:
    """One process doing everything to a tree that users and programs do.

    Several of them work in the same tree without knowing of each other, so
    they constantly move and delete things from under each other's feet.
    """

    def __init__(self, top, outside, seed, links=True):
        self.top, self.outside = top, outside
        self.pick = random.Random(seed)
        self.count = 0
        # What each is worth in the draw.  Slightly more is made than removed.
        self.choices = [
            (14, self.create), (14, self.append), (6, self.overwrite),
            (6, self.truncate), (9, self.rename), (4, self.replace),
            (9, self.make_tree), (5, self.move_tree), (2, self.leave),
            (3, self.come_back), (4, self.hard_link), (2, self.symlink),
            (8, self.delete), (2, self.delete_tree), (2, self.same_name),
            (1, self.exchange), (3, self.write_while_moving)]
        if os.getuid():
            self.choices.append((2, self.lock))
        if not links:
            self.choices = [choice for choice in self.choices
                            if choice[1] != self.hard_link]

    def new_name(self):
        # Few enough names that they collide and are used again.
        return "%s%d" % (self.pick.choice("abcdefgh"), self.pick.randrange(40))

    def directory(self, deepest=7):
        path = self.top
        for _ in range(self.pick.randrange(deepest)):
            below = [entry.name for entry in os.scandir(path)
                     if entry.is_dir(follow_symlinks=False)]
            if not below:
                break
            path += "/" + self.pick.choice(below)
        return path

    def tree(self):
        """A directory to lose with all that is in it: mostly a small one, or
        there would soon be nothing left to work with, and never the top."""
        path = max((self.directory() for _ in range(3)),
                   key=lambda path: path.count("/"))
        if path == self.top or path.count("/") < self.top.count("/") + 3 \
                and self.pick.random() < 0.95:
            raise FileNotFoundError
        return path

    def file(self):
        for _ in range(4):
            where = self.directory()
            files = [entry.path for entry in os.scandir(where)
                     if entry.is_file(follow_symlinks=False)]
            if files:
                return self.pick.choice(files)
        raise FileNotFoundError

    def data(self):
        return b"x" * self.pick.choice((1, 10, 100, 1000, 9000))

    def create(self):
        with open("%s/%s" % (self.directory(), self.new_name()), "wb") as f:
            f.write(self.data())

    def append(self):
        with open(self.file(), "ab", buffering=0) as f:
            for _ in range(self.pick.choice((1, 1, 5, 40))):
                f.write(self.data())

    def overwrite(self):
        with open(self.file(), "r+b") as f:
            f.write(self.data())

    def truncate(self):
        os.truncate(self.file(), self.pick.randrange(5000))

    def rename(self):
        os.rename(self.file(), "%s/%s" % (self.directory(), self.new_name()))

    def replace(self):
        """How editors save: write a new file, rename it over the old."""
        path = self.file()
        with open(path + "~", "wb") as f:
            f.write(self.data())
        os.rename(path + "~", path)

    def make_tree(self):
        path = "%s/%s" % (self.directory(), self.new_name())
        for _ in range(self.pick.randrange(1, 4)):
            os.mkdir(path)
            for _ in range(self.pick.randrange(4)):
                with open("%s/%s" % (path, self.new_name()), "wb") as f:
                    f.write(self.data())
            path += "/" + self.new_name()

    def move_tree(self):
        os.rename(self.tree(), "%s/%s" % (self.directory(), self.new_name()))

    def leave(self):
        os.rename(self.tree(), "%s/%s" % (self.outside, self.new_name()))

    def come_back(self):
        for name in os.listdir(self.outside)[:1]:
            os.rename("%s/%s" % (self.outside, name),
                      "%s/%s" % (self.directory(), self.new_name()))

    def hard_link(self):
        os.link(self.file(), "%s/%s" % (self.directory(), self.new_name()))

    def symlink(self):
        os.symlink(self.pick.choice((".", "..", "nowhere", self.top)),
                   "%s/%s" % (self.directory(), self.new_name()))

    def delete(self):
        os.unlink(self.file())

    def delete_tree(self):
        shutil.rmtree(self.tree(), ignore_errors=True)

    def same_name(self):
        path = self.tree()
        shutil.rmtree(path)
        os.mkdir(path)
        with open(path + "/again", "wb") as f:
            f.write(self.data())

    def exchange(self):
        first, second = self.tree(), self.pick.choice(
            (self.directory, self.file))()
        _libc.syscall(316, -100, first.encode(), -100, second.encode(), 2)

    def write_while_moving(self):
        path = self.file()
        with open(path, "ab", buffering=0) as f:
            f.write(self.data())
            os.rename(path, "%s/%s" % (self.directory(), self.new_name()))
            f.write(self.data())

    def lock(self):
        path = self.tree()
        os.chmod(path, self.pick.choice((0o000, 0o400, 0o755, 0o755)))
        if self.pick.random() < 0.7:
            os.chmod(path, 0o755)

    def run(self, until, counter):
        weights = [weight for weight, _ in self.choices]
        actions = [action for _, action in self.choices]
        os.umask(0o022)
        while time.monotonic() < until:
            for action in self.pick.choices(actions, weights, k=50):
                try:
                    action()
                    self.count += 1
                except OSError:
                    pass               # someone else was there first
        with counter.get_lock():
            counter.value += self.count


def unlock(top):
    """Make everything readable again, so that it can be deleted."""
    for path, dirs, _files in os.walk(top):
        for name in dirs:
            if not os.path.islink(os.path.join(path, name)):
                os.chmod(os.path.join(path, name), 0o755)


def compare(running, index, top):
    """Every total against a full scan: (compared, wrong, wrong marks, ...)"""
    answer = running.ask("totals", top)
    got = answer["totals"]
    want = index.index_tree(top)
    wrong, boasts = [], 0
    for path in set(got) | set(want):
        mine, right = got.get(path), want.get(path)
        if right is None and mine[0] == 0 and mine[1]:
            continue    # unreadable: nothing in it counts, for either of them
        if mine is None or right is None or mine[0] != right[1]:
            wrong.append(path)
            # Wrong is one thing, wrong while claiming to be exact another.
            # Folders it has not heard of get an error, so they claim nothing.
            boasts += mine is not None and right is not None and not mine[2]
    marks = sum(1 for path in set(got) & set(want)
                if bool(got[path][1]) != (len(want[path]) > 2))
    return len(want), wrong, boasts, marks


def wrong_files(running, index, top, wrong):
    """The directories whose own files are wrong, and not only those below."""
    return [path for path in wrong
            if not any(other != path and other.startswith(path + "/")
                       for other in wrong)][:3]


# --- the measurements --------------------------------------------------------

def correctness(options):
    index = load_index()
    first, _, last = options.seeds.partition("-")
    for seed in range(int(first), int(last or first) + 1):
        box = tempfile.mkdtemp(prefix="tracker-", dir=options.work)
        top, outside = box + "/home", box + "/outside"
        os.mkdir(outside)
        make_tree(top, 300, 3000, seed)
        extra = [] if options.max_watches is None else [
            "--max-watches", options.max_watches, "--recheck", 5]
        with Running(top, *extra) as running:
            counter = multiprocessing.Value("q", 0)
            until = time.monotonic() + options.seconds
            workers = [multiprocessing.Process(
                target=Disorder(top, outside, seed * 1000 + number,
                                not options.no_links).run,
                args=(until, counter)) for number in range(options.workers)]
            for worker in workers:
                worker.start()
            if options.freeze:
                # Stopped, it cannot read events, and they are sure to pile
                # up past what the kernel keeps.
                time.sleep(options.seconds / 3)
                running.process.send_signal(signal.SIGSTOP)
                time.sleep(options.seconds / 3)
                running.process.send_signal(signal.SIGCONT)
            for worker in workers:
                worker.join()
            caught_up = running.settle()
            time.sleep(1)
            compared, wrong, boasts, marks = compare(running, index, top)
            row = dict(
                what="correctness", seed=seed,
                hard_links=not options.no_links, operations=counter.value,
                compared=compared, wrong=len(wrong), wrong_marks=marks,
                caught_up_after=caught_up and round(caught_up, 2))
            if options.max_watches is not None:
                row["wrong_but_called_exact"] = boasts
                running.recheck()
                again = compare(running, index, top)
                row["wrong_after_recheck"] = len(again[1])
            if wrong:
                row["where"] = [
                    path[len(top):] or "/" for path in
                    wrong_files(running, index, top, wrong)]
                if options.keep and options.max_watches is None:
                    row["kept"] = box
            status = running.ask("status")
            row.update(events=status.get("events", 0),
                       overflows=status.get("overflows", 0),
                       sweeps=status["sweeps"][1:],
                       cpu=round(running.cpu(), 1),
                       followed=status["watches"],
                       watches_leaked=running.kernel_watches()
                       - status["watches"],
                       pss_mb=round(running.pss() / 1e6, 1),
                       not_followed=status["not followed"])
        say(**row)
        if "kept" not in row:
            unlock(box)
            shutil.rmtree(box)


def busywork(top, until, seed):
    """Changes of every kind that leave the total alone."""
    pick = random.Random(seed)
    mine = [entry.path for entry in os.scandir(top) if entry.is_dir()]
    names = []
    while time.monotonic() < until.value:
        for _ in range(20):
            where = pick.choice(mine)
            path = "%s/busy-%d-%d" % (where, seed, pick.randrange(2000))
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY))
            names.append(path)
        path = names[pick.randrange(len(names))]
        with open(path, "ab", buffering=0) as f:
            f.write(b"x" * 500)
            f.truncate(0)
        os.rename(path, path + ".moved")
        os.unlink(path + ".moved")
        names.remove(path)
        if len(names) > 1000:
            for path in names:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            names.clear()
        time.sleep(0.001)


def delay(options):
    box = tempfile.mkdtemp(prefix="tracker-", dir=options.work)
    top = box + "/home"
    make_tree(top, options.directories, options.files)
    pick = random.Random(5)
    places = [path for path, _dirs, _files in os.walk(top)]
    with Running(top) as running:
        for load in (0, 1, 3):
            until = multiprocessing.Value("d", time.monotonic() + 3600)
            workers = [multiprocessing.Process(
                target=busywork, args=(top, until, seed))
                for seed in range(load)]
            for worker in workers:
                worker.start()
            time.sleep(0.5)
            began, cpu = time.monotonic(), running.cpu()
            events = running.ask("status")["events"] if load else 0
            taken, given_up = [], 0
            total = None
            if load:
                running.settle(1)
            total = running.ask("total", top)["bytes"]
            for _ in range(options.samples):
                time.sleep(pick.uniform(0.12, 0.3))
                size = pick.randrange(1, 100000)
                with open(pick.choice(places) + "/probe", "ab") as f:
                    f.truncate(f.tell() + size)
                changed = time.monotonic()
                total += size
                while running.ask("total", top)["bytes"] != total:
                    if time.monotonic() - changed > 10:
                        given_up += 1
                        break
                    time.sleep(0.0005)
                taken.append(time.monotonic() - changed)
            seconds = time.monotonic() - began
            status = running.ask("status")
            say(what="delay", busy_processes=load, samples=len(taken),
                median_ms=round(statistics.median(taken) * 1000, 1),
                worst_ms=round(max(taken) * 1000, 1), given_up=given_up,
                events_per_second=round((status.get("events", 0) - events)
                                        / seconds) if load else None,
                overflows=status.get("overflows", 0),
                cpu_percent=round((running.cpu() - cpu) / seconds * 100, 1))
            until.value = 0
            for worker in workers:
                worker.join()
            running.settle()
    shutil.rmtree(box)


def slabs():
    with open("/proc/slabinfo") as source:
        rows = [line.split() for line in source.readlines()[2:]]
    return {row[0]: (int(row[1]), int(row[3])) for row in rows}


def memory(options):
    box = None
    top = options.tree
    if top is None:
        box = tempfile.mkdtemp(prefix="tracker-", dir=options.work)
        top = box + "/home"
        began = time.monotonic()
        make_tree(top, options.directories, options.files)
        say(what="tree made", seconds=round(time.monotonic() - began, 1))
    with tempfile.TemporaryDirectory(dir=options.work) as empty, \
            Running(empty) as running:
        base = running.pss()
    before = slabs() if os.getuid() == 0 else {}
    with Running(top, "--max-watches", 10 ** 7) as running:
        after = slabs() if before else {}
        status = running.ask("status")
        pss = running.pss()
        grown = {name: (after[name][0] - before[name][0], after[name][1])
                 for name in after if name in before}
        kernel = {name: "%+d x %d B" % grown[name] for name in sorted(
            grown, key=lambda name: -abs(grown[name][0] * grown[name][1]))[:7]}
        say(what="memory", tree=options.tree or "made",
            directories=status["directories"], files=status["files"],
            watches=status["watches"], start_seconds=status["sweeps"][0],
            start_cpu=round(running.cpu(), 2),
            pss_mb=round(pss / 1e6, 1), pss_empty_mb=round(base / 1e6, 1),
            kernel_objects=kernel)
    if box:
        shutil.rmtree(box)


def grow(path, seconds, speed=100e6):
    """One file at `speed` bytes a second, in pieces of 128 KiB like cp."""
    piece, written = b"x" * 131072, 0
    began = time.monotonic()
    with open(path, "wb", buffering=0) as f:
        while time.monotonic() - began < seconds:
            f.write(piece)
            written += len(piece)
            ahead = written / speed - (time.monotonic() - began)
            if ahead > 0:
                time.sleep(ahead)
    return written


def make_archive(box):
    """20,000 small files in 1,500 directories, the size of a node_modules."""
    source = box + "/source"
    make_tree(source, 1500, 0, 7)
    places = [path for path, _dirs, _files in os.walk(source)]
    pick = random.Random(7)
    for number in range(20000):
        with open("%s/f%d.js" % (pick.choice(places), number), "wb") as f:
            f.write(b"y" * int(min(pick.lognormvariate(7, 1.2), 60000)))
    subprocess.run(["tar", "cf", box + "/archive.tar", "-C", box, "source"],
                   check=True)
    shutil.rmtree(source)
    return box + "/archive.tar"


def app_loop(top, flag):
    """What the extension does with one folder on screen that keeps changing:
    measure it, at most once a second and at most a quarter of the time."""
    from nautilus_stub import load_extension
    app = load_extension()
    print("ready", flush=True)
    sys.stdin.readline()
    count, spent, cpu = 0, [], time.process_time()
    while True:
        more = os.path.exists(flag)
        began = time.monotonic()
        size, _partial = app.directory_size(top)
        cost = time.monotonic() - began
        spent.append(cost)
        count += 1
        if not more:
            break
        wait = began + min(app.REFRESH_MAX_MS / 1000, max(
            app.REFRESH_MIN_MS / 1000, cost * app.REFRESH_COST_FACTOR))
        while time.monotonic() < wait and os.path.exists(flag):
            time.sleep(0.02)
    print(json.dumps({"measured": count, "bytes": size,
                      "cpu": time.process_time() - cpu,
                      "seconds_each": statistics.median(spent)}), flush=True)


def with_app(top, box, work):
    """Run `work` while the extension's loop follows `top`."""
    flag = box + "/changing"
    open(flag, "w").close()
    app = subprocess.Popen([sys.executable, __file__, "app-loop", top, flag],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           text=True)
    app.stdout.readline()
    app.stdin.write("go\n")
    app.stdin.flush()
    began = time.monotonic()
    work()
    seconds = time.monotonic() - began
    os.unlink(flag)
    answer = json.loads(app.stdout.readline())
    app.wait()
    answer["right_after"] = round(time.monotonic() - began - seconds, 2)
    answer["seconds"] = round(seconds, 2)
    return answer


def processor(options):
    box = tempfile.mkdtemp(prefix="tracker-", dir=options.work)
    top = box + "/home"
    make_tree(top, options.directories, options.files)
    archive = make_archive(box)
    places = [path for path, _dirs, _files in os.walk(top)]
    deep = max(places, key=lambda path: path.count("/"))

    def grow_one():
        grow(deep + "/download", 10)

    def unpack():
        os.mkdir(top + "/unpacked")
        subprocess.run(["tar", "xf", archive, "-C", top + "/unpacked"],
                       check=True)

    def unpack_slowly():
        """As from a download or a package manager: over ten seconds."""
        os.mkdir(top + "/unpacked")
        size, began = os.path.getsize(archive), time.monotonic()
        tar = subprocess.Popen(["tar", "xf", "-", "-C", top + "/unpacked"],
                               stdin=subprocess.PIPE)
        with open(archive, "rb") as source, tar.stdin:
            while piece := source.read(16384):
                tar.stdin.write(piece)
                ahead = began + 10 * source.tell() / size - time.monotonic()
                if ahead > 0:
                    time.sleep(ahead)
        tar.wait()

    def scatter():
        """One new file at a time in folders that are watched already, which
        is the most work that a file can make."""
        spots = random.Random(9)
        for number in range(20000):
            with open("%s/scattered%d" % (spots.choice(places), number),
                      "wb") as f:
                f.write(b"x" * 500)

    def gather():
        spots = random.Random(9)
        for number in range(20000):
            os.unlink("%s/scattered%d" % (spots.choice(places), number))

    def remove():
        shutil.rmtree(top + "/unpacked")

    jobs = (("a file growing at 100 MB/s", grow_one),
            ("unpacking 20,000 files at full speed", unpack),
            ("deleting them", remove),
            ("unpacking 20,000 files in 10 s", unpack_slowly),
            ("deleting them", remove),
            ("20,000 new files in folders that exist", scatter),
            ("deleting them", gather))
    index = load_index()
    with Running(top) as running:
        time.sleep(1)
        cpu = running.cpu()
        time.sleep(options.idle)
        say(what="processor", doing="nothing", seconds=options.idle,
            cpu_ms=round((running.cpu() - cpu) * 1000, 2))
        for name, work in jobs:
            before, cpu = running.ask("status"), running.cpu()
            began = time.monotonic()
            work()
            seconds = time.monotonic() - began
            late = running.settle()
            used = running.cpu() - cpu
            status = running.ask("status")
            events = status["events"] - before.get("events", 0)
            say(what="processor", doing=name, who="tracker",
                seconds=round(seconds, 2), cpu_s=round(used, 3),
                cpu_percent=round(used / (seconds + late) * 100, 1),
                right_after=round(late, 2), events=events,
                looked_at=status.get("names looked at", 0)
                - before.get("names looked at", 0),
                directories_read=status["directories read"]
                - before["directories read"],
                overflows=status.get("overflows", 0),
                wrong=len(compare(running, index, top)[1]))
    os.unlink(deep + "/download")
    for name, work in jobs:
        answer = with_app(top, box, work)
        say(what="processor", doing=name, who="app",
            seconds=answer["seconds"], cpu_s=round(answer["cpu"], 3),
            cpu_percent=round(answer["cpu"] / (
                answer["seconds"] + answer["right_after"]) * 100, 1),
            right_after=answer["right_after"], measured=answer["measured"],
            ms_each=round(answer["seconds_each"] * 1000))
    for name, work in (("unpacking, nobody watching", unpack),
                       ("deleting, nobody watching", remove)):
        began = time.monotonic()
        work()
        say(what="processor", doing=name,
            seconds=round(time.monotonic() - began, 2))
    shutil.rmtree(box)


def start(options):
    from nautilus_stub import load_extension
    app = load_extension()
    for top in options.trees:
        app.directory_size(top)          # warm
        rows = []
        for _ in range(5):
            with Running(top, "--max-watches", 10 ** 7) as running:
                status = running.ask("status")
                rows.append((status["sweeps"][0], running.cpu(),
                             running.start_seconds))
        costs = []
        for _ in range(5):
            began = time.monotonic()
            app.directory_size(top)
            costs.append(time.monotonic() - began)
        say(what="start", tree=top, directories=status["directories"],
            files=status["files"],
            scan_s=round(statistics.median(row[0] for row in rows), 3),
            scan_worst_s=round(max(row[0] for row in rows), 3),
            cpu_with_python_s=round(statistics.median(
                row[1] for row in rows), 3),
            app_measures_once_s=round(statistics.median(costs), 3))


def another_program():
    """Can another program of this user still get a watch?"""
    fd = _libc.inotify_init1(0)
    try:
        return _libc.inotify_add_watch(fd, b"/", tracker.IN_CREATE) >= 0
    finally:
        os.close(fd)


def flood_worker(top, until, seed, counter):
    """Nothing but new names, so that no two events can be merged."""
    pick, count = random.Random(seed), 0
    places = [path for path, _dirs, _files in os.walk(top)]
    create, unlink, close = os.open, os.unlink, os.close
    while time.monotonic() < until:
        where = "%s/%d-" % (pick.choice(places), seed)
        for number in range(100):
            close(create(where + str(number), os.O_CREAT | os.O_WRONLY))
        for number in range(100):
            unlink(where + str(number))
        count += 200
    with counter.get_lock():
        counter.value += count


def flood(options):
    """As many events as this machine can make: when does it lose some?"""
    index = load_index()
    box = tempfile.mkdtemp(prefix="tracker-", dir=options.work)
    top = box + "/home"
    make_tree(top, options.directories, options.files)
    for workers in (1, 2, 4, 8, 16):
        with Running(top) as running:
            counter = multiprocessing.Value("q", 0)
            until, cpu = time.monotonic() + 6, running.cpu()
            processes = [multiprocessing.Process(
                target=flood_worker, args=(top, until, seed, counter))
                for seed in range(workers)]
            for process in processes:
                process.start()
            for process in processes:
                process.join()
            late = running.settle()
            status = running.ask("status")
            _compared, wrong, _boasts, _marks = compare(running, index, top)
            say(what="flood", processes=workers,
                events_per_second=round(counter.value / 6),
                overflows=status.get("overflows", 0),
                sweeps=status["sweeps"][1:],
                caught_up_after=late and round(late, 2),
                cpu_percent=round((running.cpu() - cpu) / 6 * 100),
                wrong=len(wrong), pss_mb=round(running.pss() / 1e6, 1))
    shutil.rmtree(box)


def recovery(options):
    """One overflow on purpose: how long until every total is right again?"""
    index = load_index()
    box = tempfile.mkdtemp(prefix="tracker-", dir=options.work)
    top = box + "/home"
    make_tree(top, options.directories, options.files)
    pick = random.Random(3)
    places = [path for path, _dirs, _files in os.walk(top)]
    with Running(top, "--max-watches", 10 ** 7) as running:
        running.process.send_signal(signal.SIGSTOP)
        for number in range(20000):
            with open("%s/lost%d" % (pick.choice(places), number), "wb") as f:
                f.write(b"x" * 100)
        cpu, began = running.cpu(), time.monotonic()
        running.process.send_signal(signal.SIGCONT)
        # Give it a moment to notice; it cannot be asked before that.
        while not running.ask("status").get("overflows"):
            time.sleep(0.001)
        running.settle()
        seconds = time.monotonic() - began
        compared, wrong, _boasts, _marks = compare(running, index, top)
        status = running.ask("status")
        say(what="recovery", directories=status["directories"],
            files=status["files"], overflows=status["overflows"],
            seconds=round(seconds, 2), first_scan=status["sweeps"][0],
            cpu_s=round(running.cpu() - cpu, 2), compared=compared,
            wrong=len(wrong))
    shutil.rmtree(box)


def limit(options):
    """Fewer watches than directories."""
    index = load_index()
    box = tempfile.mkdtemp(prefix="tracker-", dir=options.work)
    top = box + "/home"
    make_tree(top, options.directories, options.files)
    allowed = options.max_watches or options.directories // 3
    with Running(top, "--max-watches", allowed, "--recheck", 5) as running:
        status = running.ask("status")
        answer = running.ask("total", top)
        others = "find one" if another_program() else "find none left"
        # Grow a file in every tenth directory.
        for number, (path, _dirs, _files) in enumerate(os.walk(top)):
            if number % 10 == 0:
                with open(path + "/grown", "wb") as f:
                    f.write(b"z" * 1000)
        time.sleep(0.3)
        running.settle()
        compared, wrong, boasts, _marks = compare(running, index, top)
        cpu, checks = running.cpu(), status.get("re-checks", 0)
        running.recheck()
        later = compare(running, index, top)
        after = running.ask("status")
        say(what="limit", directories=status["directories"],
            watches=status["watches"], not_followed=status["not followed"],
            top_status=answer["status"], other_programs=others,
            pss_mb=round(running.pss() / 1e6, 1), compared=compared,
            wrong_at_once=len(wrong), wrong_but_called_exact=boasts,
            wrong_after_recheck=len(later[1]),
            cpu_ms_per_recheck=round((running.cpu() - cpu) * 1000 / (
                after["re-checks"] - checks)))
    shutil.rmtree(box)


def main():
    parser = argparse.ArgumentParser(description="Repeat the measurements.")
    parser.add_argument("what", choices=(
        "correctness", "delay", "memory", "processor", "start", "limit",
        "flood", "recovery", "app-loop"))
    parser.add_argument("trees", nargs="*")
    parser.add_argument("--work", default=tempfile.gettempdir())
    parser.add_argument("--seeds", default="1-4")
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--freeze", action="store_true")
    parser.add_argument("--no-links", action="store_true",
                        help="no hard links in the disorder")
    parser.add_argument("--keep", action="store_true",
                        help="keep the tree if a total was wrong")
    parser.add_argument("--max-watches", type=int)
    parser.add_argument("--directories", type=int, default=6900)
    parser.add_argument("--files", type=int, default=81000)
    parser.add_argument("--samples", type=int, default=60)
    parser.add_argument("--idle", type=float, default=30)
    parser.add_argument("--tree")
    parser.add_argument("--tracker", metavar="PROGRAM",
                        help="measure this one instead of tracker.py")
    options = parser.parse_args()
    if options.tracker:
        TRACKER[:] = [os.path.abspath(options.tracker)]
    if options.what == "app-loop":
        app_loop(*options.trees)
        return
    globals()[options.what](options)


if __name__ == "__main__":
    main()
