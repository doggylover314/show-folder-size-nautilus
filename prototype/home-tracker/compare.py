#!/usr/bin/env python3
"""The same work for several versions in turn, side by side.

    compare.py small  PROGRAM...    20,000 small changes, spread out
    compare.py steady PROGRAM...    a growing file, unpacking, and the delay
    compare.py links  PROGRAM...    20,000 hard links to a store, as pnpm makes
    compare.py after  PROGRAM...    the memory that is left after heavy work

measure.py looks at one version in more ways.  This is for choosing between
versions, so everything is done on the same tree.  About a minute each for two
versions.  The times are processor time of the tracker, with the kernel's part.
"""
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time

import measure


def spend(running, work):
    """Processor time in ms until all is right again, and how late that was."""
    before = running.cpu()
    work()
    late = running.settle()
    return round((running.cpu() - before) * 1000), late or 0


def small(top, _archive, running):
    places = [path for path, _dirs, _files in os.walk(top)]

    def each(count, seed, action):
        pick = random.Random(seed)
        for number in range(count):
            action(pick.choice(places), number)

    def make(place, number):
        with open("%s/s%d" % (place, number), "wb") as f:
            f.write(b"x" * 500)

    def temporary(place, number):
        make(place, number)
        os.unlink("%s/s%d" % (place, number))

    def save(place, number):
        with open(place + "/save~", "wb") as f:
            f.write(b"x" * (number % 900))
        os.rename(place + "/save~", place + "/save")

    for label, work in (
            ("20,000 new files", lambda: each(20000, 9, make)),
            ("20,000 files deleted", lambda: each(20000, 9, lambda place, n:
                                                  os.unlink("%s/s%d" % (place, n)))),
            ("20,000 temporary files", lambda: each(20000, 8, temporary)),
            ("10,000 files saved", lambda: each(10000, 7, save))):
        yield label, "%d ms" % spend(running, work)[0]


def steady(top, archive, running):
    deep = max((path for path, _dirs, _files in os.walk(top)),
               key=lambda path: path.count("/"))
    places = [path for path, _dirs, _files in os.walk(top)]
    yield "a file growing for 5 s", "%d ms" % spend(
        running, lambda: measure.grow(deep + "/download", 5))[0]
    for label, seconds in (("unpacking over 5 s", 5), ("...at once", 0)):
        os.mkdir(top + "/unpacked")
        yield label, "%d ms" % spend(
            running, lambda: unpack(archive, top + "/unpacked", seconds))[0]
        shutil.rmtree(top + "/unpacked")
        running.settle()
    pick, total = random.Random(5), running.ask("total", top)["bytes"]
    took = []
    for _ in range(40):
        time.sleep(pick.uniform(0.12, 0.2))
        size = pick.randrange(1, 99999)
        with open(pick.choice(places) + "/probe", "ab") as f:
            f.truncate(f.tell() + size)
        began, total = time.monotonic(), total + size
        while running.ask("total", top)["bytes"] != total:
            time.sleep(0.0002)
        took.append((time.monotonic() - began) * 1000)
    yield "delay, middle and worst", "%.1f / %.1f ms" % (
        sorted(took)[20], max(took))


def unpack(archive, where, seconds):
    size, began = os.path.getsize(archive), time.monotonic()
    tar = subprocess.Popen(["tar", "xf", "-", "-C", where],
                           stdin=subprocess.PIPE)
    with open(archive, "rb") as source, tar.stdin:
        while piece := source.read(16384):
            tar.stdin.write(piece)
            ahead = began + seconds * source.tell() / size - time.monotonic()
            if ahead > 0:
                time.sleep(ahead)
    tar.wait()


def links(top, _archive, running):
    store = []
    for number in range(20000):
        folder = "%s/store/%02x" % (top, number % 256)
        if number < 256:
            os.makedirs(folder)
        store.append("%s/%d" % (folder, number))
        with open(store[-1], "wb") as f:
            f.truncate(number % 5000)
    random.Random(2).shuffle(store)
    running.settle()

    def install(name):
        for number, path in enumerate(store):
            folder = "%s/%s/p%d" % (top, name, number // 12)
            if number % 12 == 0:
                os.makedirs(folder)
            os.link(path, "%s/f%d" % (folder, number))
            if number % 40 == 0:
                time.sleep(0.002)

    def write():
        for number in range(0, 2000, 10):
            with open("%s/one/p%d/f%d" % (top, number // 12, number),
                      "ab") as f:
                f.write(b"x" * 7)
            time.sleep(0.005)

    def remove(name):
        for number in range(0, len(store), 12):
            shutil.rmtree("%s/%s/p%d" % (top, name, number // 12))
            if number % 36 == 0:
                time.sleep(0.001)
        os.rmdir(top + "/" + name)

    for label, work in (("first project linked", lambda: install("one")),
                        ("second project linked", lambda: install("two")),
                        ("200 files written to", write),
                        ("second project deleted", lambda: remove("two")),
                        ("first project deleted", lambda: remove("one"))):
        yield label, "%d ms, right after %.2f s" % spend(running, work)
    shutil.rmtree(top + "/store")


def after(top, archive, running):
    places = [path for path, _dirs, _files in os.walk(top)]
    yield "memory at first", "%d kB" % (running.pss() // 1024)
    for turn in range(3):
        os.mkdir(top + "/unpacked")
        unpack(archive, top + "/unpacked", 0)
        running.settle()
        shutil.rmtree(top + "/unpacked")
        for undo in (False, True):
            pick = random.Random(turn)
            for number in range(4000):
                path = "%s/s%d" % (pick.choice(places), number)
                if undo:
                    os.unlink(path)
                else:
                    open(path, "wb").close()
            running.settle()
        for place in places[5:40]:      # folders with 200 files, see main()
            for _ in range(3):
                with open(place + "/many7", "ab") as f:
                    f.write(b"x")
                time.sleep(0.002)
        running.settle()
    yield "...right after the work", "%d kB" % (running.pss() // 1024)
    time.sleep(15)
    yield "...15 s later", "%d kB" % (running.pss() // 1024)


def main():
    if len(sys.argv) < 3 or sys.argv[1] not in ("small", "steady", "links",
                                                "after"):
        sys.exit(__doc__)
    what, programs = globals()[sys.argv[1]], sys.argv[2:]
    index = measure.load_index()
    box = tempfile.mkdtemp(prefix="compare-")
    top = box + "/home"
    measure.make_tree(top, 6900, 81000)
    archive = measure.make_archive(box)
    if what is after:
        for place in [path for path, _d, _f in os.walk(top)][5:40]:
            for number in range(200):
                open("%s/many%d" % (place, number), "wb").close()
    rows = {}
    for program in programs:
        measure.TRACKER[:] = [os.path.abspath(program)]
        with measure.Running(top) as running:
            for label, value in what(top, archive, running):
                rows.setdefault(label, []).append(value)
            wrong = len(measure.compare(running, index, top)[1])
            rows.setdefault("wrong totals at the end", []).append(str(wrong))
    print("%-26s%s" % ("", "".join("%-32s" % path[-30:] for path in programs)))
    for label, values in rows.items():
        print("%-26s%s" % (label, "".join("%-32s" % v for v in values)))
    shutil.rmtree(box)


if __name__ == "__main__":
    main()
