#!/usr/bin/env python3
"""Many short bursts of random changes, with a full comparison after each.

    stress.py PROGRAM [--seconds 50] [--processes 4] [--seed 1]
    stress.py PROGRAM --links           how often hard links make it wrong

measure.py correctness compares once, after 20 seconds of changes, by which
time most faults have been painted over by later changes.  This compares after
every burst, and prints the first differences with what is on the disk.

With hard links some totals will be wrong: see "What goes wrong, and when" in
README.md.  So then it does not stop, but starts again with a new tree and
counts.
"""
import argparse
import json
import multiprocessing
import os
import random
import shutil
import sys
import tempfile
import time

import measure


def one(options, number, found):
    seed = options.seed + number
    pick = random.Random(seed)
    index = measure.load_index()
    measure.TRACKER[:] = [os.path.abspath(options.program)]
    bursts = compared = went_wrong = 0
    until = time.monotonic() + options.seconds
    while time.monotonic() < until and not found.value:
        box = tempfile.mkdtemp(prefix="stress-", dir=options.work)
        top, outside = box + "/home", box + "/outside"
        os.mkdir(outside)
        measure.make_tree(top, 100, 500, pick.randrange(10 ** 6))
        with measure.Running(top) as running:
            for _ in range(40):
                if time.monotonic() > until or found.value:
                    break
                counter = multiprocessing.Value("q", 0)
                first = pick.randrange(10 ** 9)
                length = pick.choice((0.02, 0.05, 0.15, 0.4))
                workers = [multiprocessing.Process(
                    target=measure.Disorder(top, outside, first + extra,
                                            options.links).run,
                    args=(time.monotonic() + length, counter))
                    for extra in range(2)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join()
                running.settle()
                time.sleep(pick.choice((0, 0, 0.2)))
                running.settle()
                count, wrong, _boasts, marks = measure.compare(
                    running, index, top)
                bursts, compared = bursts + 1, compared + count
                if options.links and not marks:
                    if wrong:
                        went_wrong += 1
                        break
                elif wrong or marks:
                    with found.get_lock():
                        if found.value:
                            break
                        found.value = 1
                    got = running.ask("totals", top)["totals"]
                    want = index.index_tree(top)
                    print("WRONG after %d bursts, seed %d, marks %d" % (
                        bursts, seed, marks))
                    for path in sorted(wrong)[:6]:
                        try:
                            on_disk = sorted(os.listdir(path))[:8]
                        except OSError as error:
                            on_disk = error
                        print("  %s\n    tracker %s\n    right   %s\n    "
                              "on disk %s" % (path[len(top):] or "/",
                                              got.get(path), want.get(path),
                                              on_disk), flush=True)
                    print("  %s" % json.dumps(running.ask("status"))[:900])
        measure.unlock(box)
        shutil.rmtree(box)
    print("process %d: %d bursts, %d totals%s" % (
        number, bursts, compared, ", wrong after %d of the bursts" % went_wrong
        if options.links else ""), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("program")
    parser.add_argument("--seconds", type=float, default=50)
    parser.add_argument("--processes", type=int, default=4)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--links", action="store_true")
    parser.add_argument("--work", default=tempfile.gettempdir())
    options = parser.parse_args()
    found = multiprocessing.Value("i", 0)
    all_of_them = [multiprocessing.Process(target=one, args=(
        options, number, found)) for number in range(options.processes)]
    for process in all_of_them:
        process.start()
    for process in all_of_them:
        process.join()
    # One that ended early has compared nothing, which must not look like success.
    broken = sum(process.exitcode != 0 for process in all_of_them)
    if broken:
        print("%d of %d processes ended with an error" % (
            broken, len(all_of_them)))
    print("FAILED" if found.value or broken else "all right")
    sys.exit(bool(found.value or broken))


if __name__ == "__main__":
    main()
