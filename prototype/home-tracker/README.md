# Prototype: following a home folder instead of re-scanning it

This answers one question: could a small background process that follows file
operations replace measuring folders again and again? It is not part of the
app. Nothing installs it, and the extension does not know about it.

**Short answer:** it works and it is fast. The numbers below are those of this
first version in Python. [`../combined`](../combined/NOTES.md) does the same in C
with 0.9 MB of memory instead of 17, and is the one to build on.

`tracker.py` reads the home folder once, asks the kernel to report every change
in it (inotify), and remembers the size of every file. After a change it looks
at that one file and adds the difference to the folders above it.

## Running it

```bash
python3 tracker.py                    # follow the home folder, until Ctrl-C
python3 tracker.py --ask ~/Downloads  # in another terminal
python3 tracker.py --status

python3 test_tracker.py               # 79 checks, about 15 seconds
python3 check_any.py                  # 102 more, for any version, 30 seconds
python3 measure.py correctness        # and delay, memory, processor, start,
                                      # limit, flood, recovery
```

It needs only Python 3 and runs as an ordinary user. `measure.py` also needs
PyGObject, because the app's own code decides what is right. It works in a new
folder below `--work` and deletes that again.

Each answer has a status: `exact`, `partial` (something could not be read),
`not followed` (not enough watches) or `catching up`.

## Writing another version

Any program can take the place of `tracker.py`. `check_any.py` and `measure.py`
see it from the outside only:

```bash
python3 check_any.py ./my-tracker
python3 stress.py ./my-tracker        # compares after every burst of changes
python3 compare.py small ./this ./that    # versions side by side
python3 measure.py correctness --tracker ./my-tracker
```

**Command line.** `PROGRAM DIRECTORY --socket PATH [--max-watches N]
[--recheck SECONDS]` runs until SIGTERM, which ends it and removes the socket.
`PROGRAM --socket PATH --ask DIRECTORY` and `--status` ask a running one and
print its answer. `--max-watches` is half of
`/proc/sys/fs/inotify/max_user_watches` if not given, `--recheck` is 30. If one
is running already, it says `already running` and fails.

**Socket.** A Unix stream socket with mode 0600. One JSON object per line in,
one per line out, in the same order, any number per connection. Bytes in a path
that are not UTF-8 are written as Python does: `\udcff` for 0xff.

| request | answer |
|---|---|
| `{"ask": "total", "path": "/home/me/x"}` | `path`, `bytes`, `status`, `partial`, `other disks` (a list of mount points below it) |
| `{"ask": "totals", "path": …}` | `totals`: for each folder from there down `path: [bytes, unreadable, not followed, anything]`, of which the second and third are 0 or not |
| `{"ask": "status"}` | `catching up`, `present`, `directories`, `files`, `watches`, `not followed` (a number), `overflows`, `re-checks`, `events`, `sweeps` (seconds of the first scan, then of each scan after an overflow), `names looked at`, `directories read` |
| anything else | `error` |

`status` is one of `exact`, `partial`, `not followed` and `catching up`.
`catching up` is true from the moment that there is something unread or not yet
looked at: a question asked right after a change must never get the old total
and be told that it is exact.

## Results

2026-12-28, virtual machine with 4 processors and 16 GB, Linux 6.18, ext4,
Python 3.12. Nothing else of note was running, but it is a shared virtual
machine: expect times to differ by a quarter between runs, and the worst cases
by more. Caches were warm.

"Home" is a made-up home folder with 6,900 folders and 81,000 files. "Large
home" has 50,000 folders and 500,000 files, generated and measured, not
extrapolated. The files are empty (sparse), which makes no difference here.

### Are the totals right?

Two or three processes changed the same tree at random for 20 to 25 seconds, at
about 7,000 operations a second: creating, writing, truncating, renaming, moving
trees in and out, deleting, closing folders with `chmod`. One second later,
every total was compared with the app's own full scan.

| | runs | totals compared | wrong | overflows |
|---|---|---|---|---|
| without hard links | 15 | 327,574 | **0** | 0 |
| tracker frozen for 8 s, to lose events on purpose | 12 | 315,648 | **0** | 12 |
| with hard links | 15 | 320,823 | **187** in 13 runs | 0 |
| watches for only 3,000 of about 16,000 folders | 10 | 162,323 | 88,506, none called "exact"; 0 after the re-checks | 0 |

The kernel keeps 16,384 unread events and drops the rest. After such an
overflow everything is read again: 0.3 s for the home, 2.1 s for the large one,
and 0.6 to 4 s while the disorder went on. Without freezing the tracker it took
400,000 to 500,000 events a second to cause one, from processes doing nothing
else. With up to 16 of those, all totals were right in the end.

As a second opinion, ordinary commands (`cp -r`, `tar`, `git add`, `commit` and
`gc`, `mv` in and out, `rm -rf`, `sed -i`, `truncate`) changed a tree, and after
each step the totals were compared with what `find` adds up. All 32 were right.

### How much does it cost?

The app's column is what the extension does today for one folder on screen,
here the whole home: measure it again, at most once a second. That was run as a
loop around the app's own function, not in Nautilus.

| | tracker | app today |
|---|---|---|
| processor, nothing happening for 30 s | 0 ms | 0 (it only acts on events) |
| one file growing at 100 MB/s for 10 s | **0.05 s** | 1.2 s |
| unpacking 20,000 files in 10 s | **0.15 s** | 1.3 s |
| unpacking them at full speed (0.2 s) | **0.06 s** | 0.24 s |
| 20,000 new files, scattered over existing folders in 0.3 s | 0.31 s | **0.26 s** |
| change on disk to right total, quiet | **0.4 ms**, worst 48 ms | 0.11 to 0.13 s until it shows in Nautilus 46.4, for a small folder |
| the same with 3 busy processes (90,000 events/s) | 59 ms, worst 102 ms | not measured; up to 1 s between measurements, by its code |
| first scan, home | 0.3 s (0.5 s when the kernel had dropped the file details from memory) | 0.12 to 0.15 s to measure it once |
| first scan, large home | 2.0 to 2.3 s | not measured |
| memory, home | 17 MB | none of its own |
| memory, large home | 53 MB | none of its own |
| kernel memory, large home | 6 MB, and 59 MB that it can no longer free | at most 768 watches |

- **Memory** is about 12 MB for Python itself, 6 MB per 10,000 folders and
  2.5 MB per 100,000 files. Longer file names cost more.
- **Kernel memory** is about 120 bytes per watch, measured. Each watch also
  holds on to the kernel's record of that folder, 1,176 bytes on ext4. The size
  is measured; that it is held comes from the kernel's source.
- **Time per event is not the limit.** A changed file costs 7 to 16 µs. I
  estimate that a compiled version would use 3 to 5 times less processor time
  and about 20 MB instead of 53 MB. It would change nothing about the kernel's
  memory, the number of watches, or what inotify leaves out.

### Not enough watches

Every folder takes one watch, and the kernel limits them **per user**. All
programs of that user share them. By default the limit is 1 % of memory divided
by about 1,300 bytes: 32,000 with 4 GB, 130,000 with 16 GB (since Linux 5.11;
8,192 before that).

Do not count on the default. On this Ubuntu 24.04 the limit is **65,536**,
because the package `tracker-miner-fs`, which Nautilus depends on, sets it so in
`/usr/lib/sysctl.d/30-tracker.conf`. That is GNOME's own search, which wants
watches too.

- With 70,000 folders the tracker took all 65,536, and the next program of the
  same user got none. So it takes at most half by default. Here that is 32,768,
  too few for the large home.
- The folders nearest the top are followed first. The others are read again
  every 30 seconds, or less often if that would take more than a twentieth of
  one processor.
- One folder that is not followed makes every folder above it "not followed",
  and so the home folder itself.

## What goes wrong, and when

Each of these has a test, except where it says otherwise.

- **Hard links.** inotify names the file name that was used and is silent about
  the others. The tracker finds those by inode number, so an ordinary write
  through a second name is right within about a second. It stays wrong when
  - the other name is outside the followed folder,
  - a link is made, written through and deleted within a tenth of a second,
  - a program goes on writing to a file after the name it opened was deleted.

  Such a total is called "exact" and stays wrong until that file changes again
  or everything is read again. The 187 above come from this, as far as I can
  tell: without hard links there were none.
- **Lost events** cost a full scan each. That takes a flood of changes, or a
  tracker that gets no processor time for seconds while files change.
- **Another disk inside the folder** is left out and named in the answer. The
  extension counts it, going by its code. Being mounted and unmounted was only tested with made-up
  events, since nothing could be mounted here.
- **Network folders** changed from another computer: inotify does not report
  those, says its manual. Not tested.
- **After every login** the first scan is due again. From a cold disk it takes
  far longer than 2 seconds. Not measured.

Writing through `mmap` is not reported either, but cannot change a file's size.
`fallocate`, `sendfile` and `copy_file_range` are reported.

## Recommendation

*Written before there was a version in C. The memory of the process no longer
counts against it; the watches, the kernel's memory and the promise in the README
of the app still do.*

**Not worth building into the app.** The extension only has work while a folder
is on screen and changing, and then it costs about an eighth of one processor
for as long as the changes last, for a home of this size. The tracker would save
that. It would not look much faster: a single change shows after about 0.12 s
already, and only while changes keep coming does the extension wait up to a
second between measurements. In return, everyone would have a process
running all the time, 17 to 53 MB of memory gone (up to twice that with the
kernel's part), and half of a scarce number of watches taken from other
programs. The README of the app also promises "**no** daemon or background
service", twice, and that promise is part of why people trust it with their
files.

It would suit someone who keeps big, busy folders open all day and has a home
well under 30,000 folders. For them it could be a separate, optional package.

It would still need:

- a full scan now and then, to correct what hard links and unknown faults leave
  behind,
- a systemd user service, off by default, and a rewrite of that promise,
- the extension asking it, and measuring as it does today if there is no answer
  or it is not "exact",
- a way to cope with homes larger than the watches allow, better than reading
  them again,
- weeks on real desktops, with a browser running, on btrfs, and after suspend.

**A cheaper idea to try first**, not tested here: use this inside the extension,
only for the folders on screen. It already watches some of them. Adding the
difference for one file, instead of measuring the whole folder again, would save
most of that work without any new process.
