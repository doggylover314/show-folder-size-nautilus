# Submitting the Dolphin change to KDE

`upstream/` has the change as four commits against Dolphin v26.12.0, without
the local defaults (hidden files counted, sizes shown by default, any depth by
default). Those stay in `show-folder-size.patch` only.

| Commit | What it does |
|---|---|
| 0001 | Walk with `openat`/`fstatat` instead of `fts`: about 15% faster, same totals |
| 0002 | Count up to 4 folders at once: most of the speed-up |
| 0003 | Keep sizes across sessions; an unreadable folder shows no size |
| 0004 | "Any depth" in the folder size setting |

Each commit stands alone, so a reviewer can take 0001 and 0002 and argue about
0003. Each one was compiled on its own against v26.12.0 on Fedora 45, with no
new warnings. Only the full set (plus the local defaults) has been run and
tested in a live Dolphin.

## Steps

1. Sign in at <https://invent.kde.org> and fork
   [system/dolphin](https://invent.kde.org/system/dolphin).
2. Apply the commits to current `master`. They were made against v26.12.0,
   so expect to fix conflicts if that code has moved since:

   ```bash
   git clone https://invent.kde.org/<you>/dolphin.git && cd dolphin
   git checkout -b faster-folder-sizes origin/master
   git am /path/to/show-folder-size-nautilus/dolphin/upstream/*.patch
   ```

   The commits carry this project as author. Use
   `git commit --amend --reset-author` on each if you want them under your
   name.
3. Build and run the tests (`cmake -B build && cmake --build build && ctest
   --test-dir build`), push, and open a merge request against `master`.
4. Before opening it, read KDE's contribution guidelines. Check what they
   currently say about AI-assisted code; I don't have a verified source for
   their policy.

## Merge request text

> **Faster folder sizes: openat walk, parallel workers, persistent cache**
>
> With "Show size of contents" on, Dolphin measures one folder at a time with
> fts, and forgets every size when it quits. This series:
>
> 1. replaces fts with openat/readdir/fstatat (what GIO's
>    `g_file_measure_disk_usage()` does): about 15% faster, same totals
> 2. measures up to four folders at once
> 3. keeps sizes in `~/.cache/dolphin/folder-sizes`, shows them immediately
>    and re-counts in the background
> 4. adds "any depth" to the depth setting
>
> Measured on a view of 40 folders holding 400,000 files: 0.63 s before,
> 0.14 s after, identical totals. All runs were with a warm page cache; I
> could not measure a cold one. Four parallel walks on a spinning disk may
> gain less, or lose: the worker count is one constant
> (`MaxWorkers`) if reviewers prefer fewer.

## Questions reviewers are likely to ask

- **Spinning disks.** Not measured. If it's a concern, use 1 worker on
  rotational drives (`/sys/block/*/queue/rotational`), or add a setting.
- **Counting rules.** 0001 counts every non-directory entry's `st_size`. fts
  counted only regular files with `st_blocks > 0`, which left out symlinks and
  sparse files. That's a small, visible change and should be mentioned.
- **Cache size.** Capped at 50,000 entries, written with `QSaveFile`. At
  60-character paths that's roughly 7 MB on disk (an estimate, not measured).
