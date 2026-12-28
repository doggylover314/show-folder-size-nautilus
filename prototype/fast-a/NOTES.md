# Version A of the small tracker

`tracker.c` does what `../home-tracker/tracker.py` does, in C and in far less
memory. It is a prototype: nothing installs it and the extension does not use
it. Version B is being written separately, and the best of both will be
combined.

```bash
gcc -O2 -Wall -Wextra -o tracker tracker.c
```

## Results

2026-12-28, virtual machine with 4 processors and 16 GB, Linux 6.18, ext4, gcc
13.3, warm caches. Both programs were measured in turn on the same trees. The
values are the middle one of three rounds, those marked * the average of two.

| | tracker.py | this |
|---|---|---|
| memory, 6,900 folders and 81,000 files | 17.1 MB | **0.9 MB** |
| memory, `/usr`: 8,500 folders and 83,000 files | 18.7 MB | **1.3 MB** |
| memory, 50,000 folders and 500,000 files | 52.6 MB | **4.3 MB** |
| memory, empty folder | 11.2 MB | 0.3 MB |
| first scan, 6,900 folders | 0.38 s | 0.25 s |
| first scan, 50,000 folders | 2.36 s | 1.47 s |
| nothing happening | 0 | 0 |
| a file growing at 100 MB/s for 5 s * | 34 ms | **8 ms** |
| unpacking 20,000 files over 5 s * | 117 ms | **43 ms** |
| the same at full speed * | 130 ms | **43 ms** |
| 20,000 new files scattered over 6,900 folders * | 365 ms | **94 ms** |
| 20,000 temporary files, made and deleted there * | 207 ms | **33 ms** |
| 20,000 files deleted one by one there * | **172 ms** | 269 ms |
| 10,000 files saved by replacing them * | 344 ms | 258 ms |
| change on disk to right total, quiet, middle value * | 0.6 ms | 0.4 ms |
| overflows in 6 s with 4 / 8 / 16 processes making files | 14 / 38 / 46 | 1 / 1 / 5 |
| wrong after a burst of changes with hard links | 26 of 66 | 7 of 81 |

The overflows were counted once for each. Memory in the kernel is the same for
both: about 1.3 kB for each watched folder.

The scan times are higher than in the README of `tracker.py`, for both, because
the kernel had a million files in its cache by then.

### Is it right?

- `check_any.py`: all 96 checks, also with the address and undefined behaviour
  sanitizers of gcc.
- `stress.py`: 1.46 million totals after 520 bursts of random changes, in three
  builds (normal, with sanitizers, and with file tables nearly everywhere).
  None wrong.
- `measure.py correctness`: with overflows none wrong; with too few watches none
  wrong that was called exact, and none after the re-checks.
- 220,000 damaged requests, with sanitizers: no complaint.
- 21 rounds of making and deleting 4,000 folders: memory levels off at 0.85 MB.

`stress.py` was written because the slower tests let two faults through. Both
were in the file tables, when a folder and a file swap names. Any combined
version should be run through it, also with `TABLE_ALWAYS` 6, `TABLE_LEAST` 1 and
`TABLES_BYTES` 4096, so that the tables are used and dropped all the time.

## What makes it small and fast

1. **Files are not remembered.** After a change in a folder, that folder is read
   again. It takes some microseconds, as most folders hold few files. This is
   nearly the whole saving in memory. Cost: deleting single files from many
   folders takes more processor time than in `tracker.py`.
2. **Tables only for large or busy folders.** Folders with 1,024 files or more
   keep 48 bits of a hash of each name, the size, and the inode number, 16 bytes
   a file. Smaller ones with 32 or more get one while they change, up to 256 kB in
   all. A table for every folder with 32 files would take 1,438 kB instead of
   930 kB for the normal home.
   *Risk:* a new file whose name has the same 48 bits as another in the same
   folder makes the total wrong until the folder is read again. With 100,000
   files in one folder that is one new file in 2.8 billion.
3. **New files are added without reading the folder.** If the first thing heard
   of a name is that it was created, it had no size before. Scattered new files:
   about 300 to 90 ms. Temporary files: 155 to 28 ms, as nothing has to be looked at.
   *Risk:* counting a file twice, if the event was from before the folder was
   read. Hence `UNSURE`, see `drain()`.
4. **Folders take 40 bytes**, plus 10 to find them, plus the name. Everything is
   an index of 32 bits into one array. That array grows by moving pages instead
   of copying.
5. **Rough inode numbers.** To find the other names of a hard-linked file, it is
   enough to know which folders may hold it. The numbers are divided by 64 and
   kept as differences, about 1 byte a file. Exact ones would take 412 kB more
   for the large home and 56 kB more for the normal one.
   *Cost:* some folders are read once more for nothing.
6. **Hard links by size.** The size of each file with several names is
   remembered. Only if it changes, or a name goes, are the others looked for.
7. **Numbering the folders anew** when many are gone, and after the first scan.
   Without it: 312 kB more for the large home.
8. **Events are fetched as fast as they come**, instead of every 25 ms. That is
   why it loses fewer of them.
9. **`fchdir()` and a watch on `"."`** instead of going through
   `/proc/self/fd`. Not measured separately.
10. **No huge pages.** Made no difference here, where they are off unless asked
    for. Not measured where they are always on.

## What did not help

- **Other ways to ask for the size of a file.** `fstatat()` on a folder, on an
  `O_PATH` folder, on the working directory: 232 to 235 ns. `statx()` for the size
  only: 245 ns. Nine tenths of the first scan are spent in the kernel, most of it
  on this call, so there is little left to gain.

## Ideas that were left out

- Drop the set of watch numbers: they are handed out in ascending order, so the
  folders could be sorted by them. By calculation 5 bytes less for each folder.
- Drop the back link between neighbouring folders. 4 bytes less, but deleting a
  folder with 50,000 folders in it would become slow.
- Link statically against a small C library, to save part of the 0.3 MB that an
  empty folder takes.
- Several threads for the first scan. Sooner done, but not less work.

## Not tested

Hard drives and cold caches, btrfs, XFS, network folders, FUSE, encrypted homes,
32-bit systems, real mounting and unmounting, a real desktop over several days,
suspend. On btrfs a subvolume inside the folder counts as another disk, as in
`tracker.py`.
