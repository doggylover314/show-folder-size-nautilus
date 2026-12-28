# The combined tracker

`tracker.c` is made from [version A](../fast-a/NOTES.md) and
[version B](../fast-b/NOTES.md), which were written separately. It does what
[`tracker.py`](../home-tracker/README.md) does. Still a prototype: nothing
installs it and the extension does not use it.

```bash
gcc -O2 -Wall -Wextra -o tracker tracker.c
```

## What came from where

Version A is the base. It needs less memory for each file, and far less
processor time for new files, temporary files and many hard links.

**From version B:**

- **Names that are lost together with their folder.** Write to a file through
  one of its names, then delete that folder, move it away or close it: version A
  never looked at the file's other names again, and their total stayed wrong.
  So did `tracker.py` in three of five such cases. B had this right. Both are
  corrected, and `check_any.py` now tests it.
- **Searching for the other names at once**, not after up to a second.
- **Catching up when somebody asks**, instead of saying "catching up" until the
  rest between two rounds is over. At most about a quarter of one processor goes
  into it.

**Not taken from B:**

- *Its filter for hard links*, 15 bits for each inode number. With 20,000 linked
  files nearly every folder matches and is read again: 1,474 ms instead of 239.
- *Two bytes for each file.* A's lists take about one.
- *Starting from nothing after lost events.* A keeps its watches, and loses
  events less often.

**New, in neither of them:**

- **A deleted name only matters if something was written.** B's way of handling
  lost names would make deleting a project full of hard links as expensive as in
  B. But deleting changes no size. Only if there was a write in that folder, or
  a file was moved out of it, are the other names looked at. The events say so.
- **Memory is given back after work.** A kept 1.8 MB after heavy work and B 1.6.
  Now, ten seconds after some work was done, whatever only the work needed is
  freed, once. With nothing to do the program still never wakes up.

## Results

2026-12-28, virtual machine with 4 processors and 16 GB, Linux 6.18, ext4, warm
caches. All four were measured in turn on the same tree. The normal home has
6,900 folders and 81,000 files, the large one 50,000 and 500,000. Memory and
scans are the middle one of three rounds, small changes the average of two, the
rest was measured once. Times are processor time unless it says otherwise.

| | tracker.py | A | B | combined |
|---|---|---|---|---|
| memory, normal home | 17.2 MB | 0.9 MB | 1.3 MB | **0.9 MB** |
| memory, large home | 52.7 MB | 4.3 MB | 6.6 MB | **4.3 MB** |
| normal home, 12 s after heavy work | 21.1 MB | 1.8 MB | 1.6 MB | **1.2 MB** |
| first scan, normal home | 0.37 s | 0.16 s | 0.14 s | **0.14 s** |
| first scan, large home | 2.39 s | 1.41 s | 1.22 s | **1.24 s** |
| a file growing for 5 s | 36 ms | 9 ms | 19 ms | **9 ms** |
| unpacking 20,000 files over 5 s | 147 ms | 51 ms | 59 ms | **50 ms** |
| 20,000 new files, spread out | 468 ms | 97 ms | 381 ms | **90 ms** |
| 20,000 temporary files | 255 ms | 35 ms | 327 ms | **32 ms** |
| 20,000 files deleted one by one | **211 ms** | 284 ms | 292 ms | 251 ms |
| 10,000 files saved by replacing | 460 ms | 300 ms | 348 ms | **268 ms** |
| a project of 20,000 hard links made | 232 ms | **141 ms** | 1,474 ms | 239 ms |
| ...and deleted | 314 ms | 12 ms | 1,160 ms | **10 ms** |
| delay, quiet: middle / worst | 0.5 / 6 ms | 0.3 / 28 ms | 0.5 / 1.2 ms | **0.3 / 0.4 ms** |
| delay, 3 busy programs | 71 / 215 ms | 60 / 94 ms | 26 / 51 ms | **3 / 7 ms** |
| ...processor used meanwhile | 17.8 % | 6.6 % | 35.3 % | **5.7 %** |
| events lost, 4 / 8 / 16 programs | 14 / 38 / 46 | 1 / 1 / 5 | 10 / 5 / 3 | **1 / 0 / 2** |

The delay is from a change on the disk until a program that keeps asking gets
the right total. The events lost by `tracker.py` were counted on an earlier day.

"Memory" is that of the program. **The kernel needs about 1.3 kB more for each
watched folder**, in every version: 9 MB for the normal home and 65 MB for the
large one, by calculation. That is now by far the larger part, and inotify
offers no way around it.

The packages now raise the number of watches that Linux allows. So that this
cannot fill the memory of a small computer, the tracker takes at most half of
the watches and no more than 1/50 of the memory for them: about 130,000 folders
with 8 GB. Folders beyond that are read again every 30 seconds or less often.

An empty folder takes 0.5 MB here. Most of that is the C library, which is
shared: with more programs running, less of it is counted here.

### Is it right?

- `stress.py` without hard links: 1,035 bursts of random changes, 3.5 million
  totals, none wrong. In three builds: normal, with the address and undefined
  behaviour sanitizers, and with sanitizers, tables nearly everywhere and tidying
  up all the time (`TABLE_ALWAYS` 6, `TABLE_LEAST` 1, `TABLES_BYTES` 4096,
  `TIDY_S` 0.001, `TIDY_BYTES` 1).
- `check_any.py`: all 102 checks, in all three builds.
- `measure.py correctness`: nothing wrong after lost events, and nothing wrong
  that was called exact with too few watches.
- About 200,000 damaged requests, with sanitizers: no complaint.
- 31 rounds of making, moving and deleting 4,000 folders: memory goes up and down
  between 0.5 and 1.5 MB and does not creep. No watch was left over.

### Hard links can still be wrong

After 23 of 287 bursts, against 40 of 592 for B and 19 of 179 for A. Of 54 such
cases, all that could be told apart had the same cause: a name was made, written
through and deleted again within some milliseconds, before anybody could look. To
inotify that looks exactly like a temporary file. B looks a little sooner, which
is why it may do slightly better here. Outside of such a test this should be
rare, but the total is then called "exact" and stays wrong until something
changes in that folder.

`stress.py` used to say "all right" even if its own processes had crashed. The
author of version B noticed that, and it is corrected.

## Ideas that were left out

- Those in the notes of version A. They would save about 9 bytes for each folder,
  60 kB in the normal home.
- Linking statically: 0.9 MB for an empty folder instead of 0.5, as nothing is
  shared then.
- Remembering no inode numbers and searching the disk for other names. Saves
  about a byte for each file, but means reading every folder when somebody makes a
  hard link, which would be slow on a hard drive.

## Not tested

Hard drives and cold caches, btrfs, XFS, network folders, FUSE, encrypted homes,
32-bit systems, real mounting and unmounting, a real desktop over several days,
suspend. On btrfs a subvolume inside the folder counts as another disk.
