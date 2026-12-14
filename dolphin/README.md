# Faster folder sizes for Dolphin

Fedora KDE gets this instead of the Nautilus column. It's Fedora's own Dolphin
with one patch applied. The README's [KDE (Dolphin)](../README.md#kde-dolphin)
section covers what users see. This folder holds the patch and how it's built.

**License:** the files in this folder change Dolphin's source, so they are
GPL-2.0-or-later, like Dolphin. The rest of the repository is MIT.

| File | What it is |
|---|---|
| `show-folder-size.patch` | Everything applied to Fedora's Dolphin: the four upstream commits plus the local defaults |
| `upstream/` | The same change as four commits for KDE, without the local defaults (see `UPSTREAM.md`) |
| `build-dolphin.sh` | Builds Fedora's current Dolphin with the patch, inside a Fedora container |
| `PATCH_REVISION` | Bump when the patch changes, so a rebuild of the same Dolphin version sorts higher |

## What the patch changes

1. Walks each folder with `openat` + `readdir` + `fstatat` instead of `fts`.
   That's the same syscalls GIO's `g_file_measure_disk_usage()` makes, the
   call the Nautilus extension uses. About 15% faster on its own.
2. Counts up to four folders at once instead of one. This is most of the
   speed-up.
3. Saves sizes to `~/.cache/dolphin/folder-sizes`, shows them the moment a
   folder appears, then counts the folder again. The extension does the same,
   for the same reason: a folder's mtime doesn't change when something deeper
   inside it does.
4. Allows "any depth" in the folder-size setting.
5. Local only, not for upstream: hidden files count towards the size, sizes
   are shown instead of item counts by default, and the default depth is
   "any".

## Building by hand

```bash
podman run --rm -v "$PWD:/src:z" registry.fedoraproject.org/fedora:45 \
    /src/dolphin/build-dolphin.sh /src/dolphin-out
```

That downloads Fedora's Dolphin source package, adds the patch, and builds it,
which takes about 20 minutes. It stops without building if the patch no
longer applies.

CI does the same every day in `.github/workflows/dolphin.yml`. It runs for
each Fedora release in its matrix, builds only when Fedora has shipped a
Dolphin it hasn't patched yet, and publishes to the
`dolphin-fedora-<N>` pre-release. The Release workflow then signs the builds
into `rpm/dolphin/fedora-<N>/x86_64/` in the dnf repository.

## Tested

On Fedora 45, Dolphin 26.12.0:

- Built with Fedora's spec and flags. The patched files compile with no
  warnings.
- Installed with `dnf upgrade` on a KDE system. Sizes show by default,
  including a folder whose only file is 25 levels deep, which stock Dolphin
  showed as 0 B. Sorting by size works.
- Deleted a file deep inside a folder while Dolphin was closed. After a
  restart the folder showed the right size.
- Made a folder unreadable after its size was saved. The first build went
  on showing the saved size, which proved the cache is read but was wrong.
  The build now published shows an empty cell instead, as Dolphin does for
  remote folders. (Stock Dolphin shows "0 B" for an unreadable folder.)
- On a GNOME system, dnf refused the patched build and kept Fedora's.

Dolphin's own test suite: 27 of 32 test programs pass, including
`kfileitemmodelrolesupdatertest`, which drives the folder size code.
Unmodified Dolphin built the same way in the same container fails the same 5,
with the same 20 failing cases. They need things a build container doesn't
have: a window manager, D-Bus, and a user other than root, since root can
write to read-only folders.
