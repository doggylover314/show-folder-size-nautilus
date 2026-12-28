# Folder tracker B

I would start the combined implementation with **tracker.c**. It had the smallest PSS, the
fastest scans and the lowest CPU consumption of the two new versions.
Keep the inode filter and the directory arena. Scattered creates and
CPU under continuous load are still weaknesses compared with Python.

## Building

Both programs stand alone. The C version uses libc and Linux, the Rust
version uses the standard library and a small set of libc calls. Neither
needs a package manager at build time.

```sh
gcc -std=c11 -O2 -Wall -Wextra tracker.c -o tracker
rustc --edition=2021 -O tracker.rs -o tracker-rs
gcc -std=c11 -O2 -g -Wall -Wextra -no-pie -fsanitize=address,undefined tracker.c -o tracker-san
```

I used Fedora 45, Linux 7.3.10-300.fc45.x86_64, Ryzen 7 5800H (16 logical
CPUs), GCC 16.2.1, rustc 1.100.1, Python 3.15.3 and tmpfs under /tmp.
All tests ran as UID 1000. I unpacked Fedora's Rust tools and sanitizer
libraries locally. For the last command my machine also needed the local
library search path at link and run time. I used
`ASAN_OPTIONS=quarantine_size_mb=16:detect_leaks=1` and
`UBSAN_OPTIONS=halt_on_error=1`. I did not instrument Rust with GCC.
I ran the full C suite with ASan and UBSan, including the memory,
processor and delay commands once. I saw no sanitizer diagnostics.

## How the two versions work

Both keep **one size per directory** and two bytes per file.
There is no persistent file name, size or full file inode. On a change
they reread the immediate directory, including file metadata. They reuse
unchanged child directories. A thousand writes to one directory can
collapse to one queue entry. A single write among a million siblings
can require a million stats. This last case is the main reason to keep a
file-level cache as an option for a combined version.

* In C each directory stores its subtree total. Subtracting the child
  totals recovers the local subtotal. Replacing it adds a signed delta
  along the path to the root. Partial and unwatched counts propagate the
  same way. The saved total is 96 bits with 128-bit arithmetic. A limit
  below 2^28 tracked files and signed 64-bit sizes leave headroom.
* Rust keeps local subtotals and reduces a subtree with an explicit
  stack on demand. It uses a vector of nodes, a free list, a FIFO of
  indices and a standard hash map from watch descriptor to index.
  C uses a lazily populated array of 64-byte nodes, an intrusive FIFO,
  a free list and chained watch buckets. Both delay reuse of a removed
  queued node until it comes off the queue.
* Events invalidate listings, including deletions and both sides of an
  exchange. Each scan opens a directory, checks device and inode,
  installs the watch via /proc/self/fd, then lists that same open
  directory. A different inode forces descendant refresh and parent
  reconciliation. If a watch descriptor turns up elsewhere the old
  parent is also reconciled. Moves can cost a subtree read. Neither
  program pairs rename cookies.
* A query drains notifications again after receiving the line. Work
  outstanding at the slice boundary means “catching up”. The 25 ms
  budget is soft, checked between batches. A scan can take longer.
  The idle wait has no timeout on a covered tree. A first event arms
  a 50 ms batch window. A query can end the wait early. An absent root
  or uncovered tree requires rechecks. Watches are allocated breadth
  first on startup. The cap is shared across the tracked tree, with no
  attempt to evict other applications' watches.
* Overflow discards the tree and instance and starts a new sweep. Mount
  notifications also trigger a rebuild. An unreadable directory is
  partial. For a readable directory without search permission, a
  nonempty listing makes it partial, matching the app's treatment of an
  empty directory. Descendants of an unwatched directory inherit
  uncertainty even if they have watches themselves.

### Why a 15-bit inode tag is enough here

The tag is the low 15 bits of `ino ^ (ino >> 32)`. Bit 15 records whether
the link count exceeded one. Both old and new linked tags from dirty
directories enter a 4 KiB bitmap. A pass over **all** tags, including
names previously seen with one link, selects folders to reread. This
also handles a known alias being written and removed before the scan.
If a second listing changes the tag list, it can trigger another pass.
Outstanding passes keep the tracker busy. The first sweep also checks
aliases since a write through a later name can race the sweep.

For independent uniform tags a pair matches with probability 1/32768.
For real or hostile inodes the match rate can be 100%. Every candidate
is listed and measured independently. Equal tags never authorize copying
a size, suppressing an event or identifying a directory. An unchanged
tag list during a secondary scan still retains every old tag for the
next notification. Collisions can increase work. There is no probability
of a wrong size being copied on a collision because there is no such
operation. This does not solve missing notifications. A name outside
the tree, a new link created, written and removed between observations,
or continued writes through an unlinked open name can still leave a
wrong total labelled exact. A long listing can extend the interval.

## Measurements

Each column uses the median of three runs of the supplied memory, processor
and delay commands, with 5 seconds for idle and 60 delay samples per load.
Normal is 6,900 directories plus 81,000 files and large is 50,000 plus
500,000. Both unpack jobs handle 20,000 files. The harness reports decimal
MB rounded to 0.1, idle time from schedstat, and the program's own sweep
timer. All trees were freshly generated in memory. I ran the timed jobs
one at a time, Python first, then alternating the first C build
with Rust, then separately repeating the final C build. Other desktop
activity was not controlled. The Python tree generation itself was
faster, so small differences between runs may reflect machine load.

| Test | Python | C | Rust |
|---|---:|---:|---:|
| Empty PSS, MB | 11.2 | 0.2 | 0.7 |
| Normal PSS, MB | 17.2 | 1.1 | 1.7 |
| Normal first scan, s | 0.435 | 0.284 | 0.342 |
| Normal startup CPU, s | 0.46 | 0.27 | 0.34 |
| Large PSS, MB | 52.4 | 6.4 | 7.9 |
| Large first scan, s | 2.989 | 1.792 | 2.321 |
| Large startup CPU, s | 3.01 | 1.77 | 2.24 |
| Idle CPU over 5 s, ms | 0.0 | 0.0 | 0.0 |
| Grow at 100 MB/s CPU, s | 0.04 | 0.03 | 0.037 |
| Unpack at full speed CPU, s | 0.106 | 0.086 | 0.237 |
| Unpack over 10 s CPU, s | 0.177 | 0.112 | 0.482 |
| Scatter 20,000 files CPU, s | 0.399 | 0.608 | 0.688 |
| Quiet median delay, ms | 0.2 | 0.3 | 0.4 |
| One busy worker median delay, ms | 50.3 | 4.7 | 9.5 |
| Three busy workers median delay, ms | 72.7 | 26.9 | 27.7 |
| Three busy workers CPU, % | 18.4 | 42.6 | 46.8 |

C wins on the stated priorities. Its two PSS measurements are 16.1 and
46.0 MB below Python's. Compared with Rust the differences are 0.6 and
1.5 MB. Both took 6,900 and 50,000 watches. Neither saved kernel watches.
The implementations use different data structures and listing APIs.
The numbers do not isolate compiler performance.

C used more CPU than Python for scattered creates and less for both
unpack jobs. For the paced unpack C read
2,123 directories and inspected 27,163 file names at the median.
Python reported 1,501 directories and 1,433 name updates. Its name counter
covers different work from C's. All three Rust scatter runs overflowed
once and rebuilt.
Neither Python nor the final C build overflowed during scatter.
No processor comparison
found a wrong total, and no delay probe timed out. A faster loaded reply
also used more CPU. The delay test measures the first reply with the right
byte count, even when its status still says “catching up”.

## Checks

| Two-worker comparison | C | Rust | C with ASan and UBSan |
|---|---:|---:|---:|
| Seeds 1–4, wrong / compared | 0 / 27,378 | 0 / 26,031 | 0 / 26,985 |
| Seeds 5–8, links | 0 / 25,840 | 4 / 35,078 | 0 / 26,286 |
| Seeds 9–10, frozen | 0 / 12,221 | 0 / 28,502 | 0 / 12,712 |
| Seeds 11–12, cap of 3,000 watches | 6,002 / 13,085 | 0 / 30,641 | 6,367 / 13,381 |

Seeds 1–4 and 9–12 ran without hard links. Each Rust freeze overflowed.
The final C and instrumented C runs overflowed on seed 9. Stopping them
on seed 10 did not fill the queue. The dedicated overflow test in
check_any.py also forced two losses per build.

The last row shows stale results before rechecks. With 3,000 watches,
**zero wrong totals were called exact and zero remained wrong after
rechecks** on every build. Before rechecks, permission marks disagreed
75 times in C, 77 in the sanitizer run and zero in Rust. Uncapped
runs had zero mark differences. All twelve seeds had zero leaked
watches. Different worker throughputs and positions in the five-second
recheck interval affect the pre-recheck counts.

### Bounds and reliability

I used the supplied scripts unchanged. The randomized correctness,
stress and sanitizer jobs ran concurrently, so the operation counts
differ. The results are observations on this system, not guarantees
about other seeds or event orderings.

* Each final executable passed 96/96 in check_any.py, including permission
  tests. In 60 seconds without links the four stress workers for C checked
  1,011,481 totals in 652 bursts, Rust 916,980 in 635, instrumented C
  1,003,934 in 643. All ended with `all right`.
* With links the counts of bursts ending in a discrepancy were 44/735
  for C, 14/669 for Rust, 28/682 for instrumented C and 25/243 for
  Python. The script starts another tree after a wrong burst. These
  denominators reflect different work rates and timing.
* With links and two workers, seeds 5–8 had 0, 0, 0, 0 wrong totals
  for C, 0, 0, 0, 4 for Rust, 0, 0, 0, 0 for instrumented C and
  2, 7, 6, 7 for Python. The respective counts compared were 25,840,
  35,078, 26,286 and 21,979. I did not identify the cause of each
  individual hard-link discrepancy.
* I sent each final build 20,000 seeded random or mutated request lines,
  300 pipelined requests and round trips for eight unusual byte strings
  including malformed UTF-8. All replies decoded and the servers exited
  cleanly. Each also returned 41,505,174,165,846,492,027 bytes for nine
  names of a sparse file, updated after truncation, and handled a
  1,400-level directory chain.
* A separate 180-second correctness run, seed 23, one worker without
  links, found zero errors, zero incorrect partial marks and zero leaked
  watches in all three. The first samples, during startup, were 173 KiB
  for C, 251 KiB for Rust and 2,954 KiB for instrumented C. Around second
  180 the samples were 3,974, 3,962 and 31,311 KiB. The trees grew to
  38,781, 29,996 and 38,876 compared directories. After the bulk JSON
  response the harness reported 4.2, 4.6 and 44.9 MB. This run alone
  cannot distinguish allocator retention from tree growth.

Earlier builds failed. I initially marked every non-searchable folder
partial. That disagreed with the reference for empty readable folders.
Rust also recycled names during a binary search through the old children
and could keep deleted directories. I now determine removals before
releasing names. One intermediate Rust stress worker failed to start
during a rebuild. The script still printed `all right` because it does
not test each child exit code. I discarded that run and verified all four
worker summaries in each final run.

I also returned each tree to the same size 60 times. Each cycle made
a subtree with 500 directories and 2,000 files, waited for convergence,
deleted the subtree and waited again. The counts after each sample were
6,900 directories, 81,000 files and 6,900 watches. PSS in bytes from
one run per final executable follows. These are observations along a
single run, separate from the three-run benchmark medians.

| Cycle | C | Rust |
|---|---:|---:|
| 0 | 1,080,320 | 1,711,104 |
| 1 | 1,137,664 | 1,895,424 |
| 10 | 1,141,760 | 1,895,424 |
| 30 | 1,145,856 | 1,895,424 |
| 60 | 1,145,856 | 1,895,424 |

Both retained memory after growth. Neither grew between cycles 30
and 60 in these runs. An earlier Rust run grew another 157,696 bytes between
those points. These observations cannot rule out
slower growth over longer periods.

## What each change bought

These are three-run medians from additional C experiments on the same
machine. I reused a generated tree within each comparison. PSS is in
bytes here to show small differences hidden by measure.py's rounding.
The first six comparisons use the build just before the final attribute
change. The disposable variants were built outside the repository.

1. **Compact directory storage.** The earlier pointer-based build with
   individually allocated nodes and separate tag arrays used 1,383,424
   and 8,637,440 bytes. Integer links, packed totals and a single
   allocation for the name and tags used 1,076,224 and 6,388,736.
   Savings were 307,200 and 2,248,704 bytes. These changes were measured
   together. The earlier build also lacked the bind-mount list, the
   second alias retry and the signal-wait fix. Scan time went from 0.268 to 0.272 s and 1.779 to
   1.799 s. The arena imposes a limit and a high-water mark. A stale
   queue index could refer to a different directory without deferred
   recycling.
2. **Two-byte filter entries.** Widening each entry to eight bytes
   while keeping the filter algorithm unchanged cost 1,551,360 and
   9,169,920 bytes of PSS. Narrowing saved 475,136 and 2,781,184.
   This measures storage width alone. The price of discarding inode
   bits is extra scans on collisions, potentially all directories.
   The savings in this list overlap and should not be added together.
3. **Filter the alias pass.** After linking one existing file into
   the root and truncating it, visiting all nonempty candidate folders
   took 0.246 CPU seconds and 6,901 listings. Filtering took 0.000287 s
   and four listings. The filter still walks the resident tags and
   uses a 4 KiB bitmap. Dropping a tag too early can miss a write
   through a name that has just disappeared.
4. **Use the directory entry type.** Statting every entry took 0.289
   and 1.812 s at startup. Skipping the redundant parent-side stat for
   DT_DIR took 0.272 and 1.799 s. DT_UNKNOWN still takes the full path
   through fstatat. A type can go stale, so a child must be opened as
   a directory and replacement events must be processed.
5. **Group events for 50 ms.** On 20,000 random truncations of existing
   files in the normal tree, immediate work used 0.434 CPU seconds and
   11,024 listings. Batching used 0.394 s and 9,920 listings. The
   workload differs from creating 20,000 files in the main table.
   Waiting can hide short-lived links and fill the kernel queue. A
   client request bypasses the wait.
6. **Limit move recovery to the affected subtree.** I renamed
   directory1 away and back five times, pausing 100 ms between pairs.
   Recursively refreshing the old parent on self events took 0.746
   CPU seconds and 20,700 listings. Refreshing the parent listing
   plus the moved subtree took 0.417 s and 11,463 listings. This relies
   on reconciling both names and listening to the children's watches.
7. **Avoid recursive work for healthy directory metadata changes.**
   In a separate full-speed tar test the median went from 0.199 s
   (5,216 listings) to 0.100 s (2,813 listings). The full directory
   still gets a fresh listing. Earlier failures below it force deeper
   retries because search permission may have returned. This depends
   on propagating failure marks correctly. In the official paced unpack this
   change took C from 0.388 to 0.112 CPU seconds and from 9,450 to
   2,123 directory reads. Rust retains recursive attribute handling.
8. **Directory-level accounting.** The main table measures the complete
   change from the Python per-name implementation to each new program.
   I did not build a C or Rust implementation with an otherwise identical
   per-file index. I cannot isolate the savings from omitting names,
   caching aggregate totals, using a single event loop or the choice
   of language individually. The Rust on-demand reduction and C ancestor
   updates deserve a separate comparison in a combined implementation.

### Experiments I did not adopt

* In a flat folder with 20,000 files a 1 KiB getdents buffer used
  293,888 bytes and scanned in 0.0415 s. The 16 KiB buffer used
  310,272 bytes and took 0.0438 s. The larger buffer showed no win
  here. I kept it to accommodate long individual directory records and
  did not measure the syscall count.
* With the final attribute strategy, waiting 95 ms instead of 50 ms
  reduced CPU from 0.100 to 0.073 s for the extra unpack test and from
  0.692 to 0.564 s for scattered creates. All three scatter runs at
  95 ms overflowed, versus two at 50 ms. I kept the shorter window to
  limit exposure to transient links. I did not run the full correctness
  suite on the 95 ms variant.

## Limits and follow-up

* The limits are two million directory nodes and fewer than 2^28 file
  records. Exhausting these process-wide limits or memory can end the
  process. C marks a listing exceeding 16,777,215 files partial. Rust caps
  each name-and-tag buffer around 128 MiB. The fixed C arena reserves
  virtual space even for an empty tree. Freed slots are reused, with no
  promise that touched pages return immediately to the OS.
* Client limits include 64 connections, roughly 64 KiB per request,
  JSON depth 32, paths shorter than PATH_MAX, 64 MiB per response and
  128 MiB of queued response payload. Oversized output can produce a
  disconnect or error. Silent clients can occupy the pool. Sweep history
  retains the first 128 entries. The service assumes a private socket
  directory. It does not defend against another process replacing paths
  there between checking and unlinking.
* I did not test on Linux 5.4 itself, older libc builds, cold media,
  rotational disks, network changes, suspend, dynamic mount/unmount,
  unusual directory filesystems, a real home directory, or days of
  uninterrupted churn. The /dev mount-boundary check did run. I did
  not measure kernel slab bytes, eviction, or a real exhausted per-user
  quota. Both implementations need one inotify watch per covered
  directory. The imposed cap exercises the fallback.
* Ideas still open include caching exact names and sizes only in hot or
  very wide folders, adding a sparse inverted index for frequent link
  tags, trimming empty arena pages after a large removal, and streaming
  large responses with a bounded snapshot. Test a slow-disk scan ordered
  by inode and a capped-watches workload with a continuously changing
  working set before choosing a desktop implementation.
