# Installation guide

## The short version

Download the package for your distro — the `.deb` on Debian, Ubuntu, Mint and
Pop!\_OS, the `.rpm` on Fedora Workstation — and **double-click it**. GNOME
Software opens, you press Install, and afterwards you run `nautilus -q`. The
Total Size column turns itself on the first time the extension loads — there
is nothing to tick.

On **Fedora KDE** the same `.rpm` does not add Nautilus. It installs a
faster Dolphin instead, with your next `sudo dnf upgrade --refresh`; see
[KDE (Dolphin)](README.md#kde-dolphin).

Everything below is for installing without a package, or for changing what
the defaults gave you.

## 0. Install from a package

**Debian, Ubuntu, Mint, Pop!\_OS:**

```bash
sudo apt install ./show-folder-size-nautilus_*_amd64.deb
nautilus -q
```

On a computer with an ARM processor the file ends in `arm64.deb` instead.

Installing in a terminal like this asks where to keep the size cache. A
double-click install does **not** ask: GNOME Software drives dpkg through
PackageKit with a non-interactive debconf frontend, where every question is
answered with its default and nothing is shown. That is a property of every
`.deb` installed that way, not something this package can opt out of.

So the same settings — plus indexing your drives — live in a window instead:

```bash
show-folder-size-setup
```

or open **Folder Size Setup** from the applications menu. Use it to move the
cache, switch on-disk caching off entirely, turn the column on or off,
pre-index whole drives with a progress bar, and choose whether
[the tracker](#7-the-tracker-on-by-default-from-the-packages) starts at login.

The package also installs `show-folder-size-index` for the same indexing on
the command line.

**Fedora Workstation:**

```bash
sudo dnf install ./show-folder-size-nautilus-*.x86_64.rpm
nautilus -q
```

The `.rpm` installs exactly the same files. It asks nothing at install time in
either case — RPM has no debconf, so the system-wide default cache location
ships as `/etc/show-folder-size-nautilus.conf`, marked `%config(noreplace)` so
your edits to it survive an upgrade. Everything else is in **Folder Size
Setup**, same as above.

To build one from a clone:

```bash
sudo dnf install rpm-build gcc      # once
./build-rpm.sh
sudo dnf install dist/show-folder-size-nautilus-*.x86_64.rpm
```

`build-rpm.sh` also runs on Debian and Ubuntu (`sudo apt install rpm gcc`), since
the one compiled program in it needs nothing but glibc 2.34 or later. What a build
there cannot do is run the two validators in `%check`; it skips them with a message rather
than failing. The `.rpm` has been installed on the maintainer's Fedora
Workstation, and on Fedora 45 test systems with GNOME (Nautilus 51.2) and
with KDE (Dolphin 26.12).

## 1. Install `nautilus-python` (usually not your job)

The extension is written in Python, so Nautilus needs its Python binding, and
that is a separate package from Nautilus itself. **Three of the four install
routes handle it for you:**

| Route | What happens |
|---|---|
| `.deb`, double-clicked or via `apt` | `Depends: python3-nautilus`, so apt installs it |
| `.rpm`, double-clicked or via `dnf` | `Requires: nautilus-python`, so dnf installs it |
| `./install.sh` from a clone | installs it for you, or stops with an error |
| copying `show_folder_size.py` by hand | this section is for you |

Note that `sudo dpkg -i` and `rpm -i` are the exceptions. Neither resolves
dependencies, by design. Use `apt install ./file.deb` or
`dnf install ./file.rpm` instead and the problem disappears.

Doing it yourself:

| Distro | Command |
|---|---|
| Debian / Ubuntu / Pop!_OS / Mint | `sudo apt install python3-nautilus` |
| Fedora | `sudo dnf install nautilus-python` |
| Arch / Manjaro | `sudo pacman -S nautilus-python` |
| openSUSE | `sudo zypper install python3-nautilus` |

The name differs more than you would expect, and two of these are easy to get
wrong: Arch renamed theirs to `nautilus-python`, so the `python-nautilus` that
older guides recommend no longer exists, and openSUSE ships versioned packages
(`python313-nautilus` and so on) with `python3-nautilus` as an alias that still
resolves.

Verify it's present — one of these must exist:

```bash
ls /usr/lib/*/nautilus/extensions-4/libnautilus-python.so \
   /usr/lib64/nautilus/extensions-4/libnautilus-python.so \
   /usr/lib/nautilus/extensions-4/libnautilus-python.so
```

Both spellings are listed because both are real: Debian and Ubuntu use a
multiarch triplet (`/usr/lib/x86_64-linux-gnu/…`), Fedora and openSUSE use
`/usr/lib64`. A command written for one of them reports the package missing on
the other.

If that path doesn't exist but the package is installed, your Nautilus is
older than 4.0 and this extension will not load (see
[Version compatibility](#8-version-compatibility)).

## 2. Install the extension

Extensions live in `~/.local/share/nautilus-python/extensions/`. That
directory usually doesn't exist yet.

**Option A — download the released file:**

```bash
mkdir -p ~/.local/share/nautilus-python/extensions
curl -o ~/.local/share/nautilus-python/extensions/show_folder_size.py \
  https://raw.githubusercontent.com/doggylover314/show-folder-size-nautilus/main/show_folder_size.py
```

**Option B — from a clone:**

```bash
git clone https://github.com/doggylover314/show-folder-size-nautilus.git
cd show-folder-size-nautilus
./install.sh
```

`install.sh` installs `nautilus-python` if it is missing, then copies one file
into `~/.local/share/nautilus-python/extensions/`. It prints the command it is
about to run and goes ahead with it, because a script that only advises you to
install the dependency leaves the extension on disk in a state where nautilus
ignores it and nothing says why.

With a C compiler there (`gcc`), it also compiles the tracker into
`~/.local/bin/show-folder-size-tracker`, starts it, and writes
`~/.config/autostart/io.github.doggylover314.ShowFolderSizeIndex.desktop` so that
it starts at each login. Without a compiler, folders are measured instead.

If the install fails, or no package manager it recognises is present, it stops
with an error and copies nothing. `--skip-deps` copies the file and leaves the
package manager alone; `--uninstall` removes the extension again.

**Option C — system-wide, for all users:**

```bash
sudo mkdir -p /usr/share/nautilus-python/extensions
sudo cp show_folder_size.py /usr/share/nautilus-python/extensions/
```

## 3. Restart Nautilus

Extensions are loaded once at startup, so a running Nautilus won't see the new
file:

```bash
nautilus -q
```

This quits the background process **and closes any open file manager
windows** — save anything in progress first. The next time you open Files, the
extension loads.

## 4. The column (usually automatic)

Since v0.6.0 the column enables itself the first time the extension loads, so
normally there is nothing to do here beyond switching to **List View** — the
column only exists in list view, since grid view has no columns.

Folders briefly show `Calculating...` while the background measurement runs,
then switch to a size.

To turn it on or off yourself:

1. Open any folder in Files, in **List View**.
2. Open the **view options menu** and choose **Visible Columns…**, or
   right-click directly on the column header row.
3. Tick or untick **Total Size**.

**Unticking it sticks.** The automatic enable happens exactly once and records
the fact in `~/.config/show-folder-size-nautilus-column-added`; it will not
reappear on the next restart. Delete that file to have it enabled
automatically once more.

If it never appeared in the first place, that file is the thing to check
first — followed by the tracing in [Troubleshooting](#troubleshooting).

**Clicking the header sorts by size.** Since v1.1.0 the column sorts
numerically rather than as text, which it manages by putting a fixed-width key
of zero-width characters in front of each value — Nautilus sorts extension
columns with `strcmp` on the string it draws, and offers no other way in. The
[README](README.md#sorting-by-size) explains the whole thing. If it ever
renders wrongly on your machine, turn it off with the *Sort by size when the
header is clicked* switch in **Folder Size Setup**, or by hand:

```ini
# ~/.config/show-folder-size-nautilus.conf
numeric_sort=0
```

## 5. Choose where the cache lives (optional)

Since v0.3.0 measured sizes are cached on disk so they survive a restart. The
default is `~/.cache/show-folder-size-nautilus/`.

The easiest way to change it is **Folder Size Setup**
(`show-folder-size-setup`), which writes the file below for you. By hand:

```ini
# ~/.config/show-folder-size-nautilus.conf
cache_dir=/some/other/path
# or, to disable on-disk caching completely:
cache_dir=
```

The `.deb` asks this at install time (in a terminal install — a double-click
install cannot ask anything) and records the system-wide default in
`/etc/show-folder-size-nautilus.conf`. The `.rpm` ships that file with the
default already in it, marked `%config(noreplace)` so your edits survive an
upgrade. Either way the per-user file above overrides it.

The same two files also take `autostart_dirs=` (see
[The tracker](#7-the-tracker-on-by-default-from-the-packages)) and
`numeric_sort=` (see [4. The column](#4-the-column-usually-automatic)).

## 6. Pre-index your drives (optional)

Fills the cache up front so sizes appear immediately rather than being
measured as you browse. Either open **Folder Size Setup**, tick the drives and
press *Index selected drives now*, or use the command line:

```bash
show-folder-size-index          # asks which drives to index
nautilus -q                     # pick up the new cache
```

From a clone it's `./show-folder-size-index`. `--help` lists the rest.

Indexing only ever reads. It can be stopped at any point — drives already
finished are kept rather than discarded.

## 7. The tracker (on by default from the packages)

Both the `.deb` and the `.rpm` install a system-wide autostart entry, so every
account on the machine has folder sizes that are always right without doing
anything:

```
/etc/xdg/autostart/io.github.doggylover314.ShowFolderSizeIndex.desktop
```

It runs `show-folder-size-index --autostart`, which waits 30 seconds after login
and then becomes `show-folder-size-tracker`. That reads **your home folder and
every local drive** once, at low priority, and stays to follow every change. The
[README](README.md#at-login-the-tracker) says what it costs and what it can't
follow.

To follow something else, tick the drives in **Folder Size Setup** and press *Use
the drives ticked above*, or write it yourself:

```ini
# ~/.config/show-folder-size-nautilus.conf
# colon-separated, like PATH
autostart_dirs=/home/you:/mnt/data
```

With `tracker=0` in that file there is no tracker. The login entry then indexes
your home folder and exits, and folders are measured when you look at them.

To turn it off for your account, use the switch in **Folder Size Setup**, or
by hand:

```bash
mkdir -p ~/.config/autostart
printf '[Desktop Entry]\nType=Application\nName=Folder Size Indexing\nHidden=true\n' \
  > ~/.config/autostart/io.github.doggylover314.ShowFolderSizeIndex.desktop
```

A user file of the same name replaces the system one, and `Hidden=true` means
"do not start this". Deleting that file puts the system entry back in charge.
Do not edit or delete the file in `/etc/xdg/autostart` itself: a package
upgrade restores it, and it applies to every user rather than just you.

See what it knows, and what the login entry did:

```bash
show-folder-size-tracker --status
journalctl --user -b | grep show-folder-size
```

## 7b. Keeping it updated

Since 1.1.2, nothing to do. Installing the downloaded `.rpm` or `.deb` also
installs its repository definition and signing key, so newer versions arrive
with your normal updates:

```bash
sudo dnf upgrade                          # Fedora
sudo apt update && sudo apt upgrade       # Debian / Ubuntu
```

GNOME Software picks them up too. The first time, the package manager shows
the key's fingerprint and asks you to trust it. The README's
[Updates are automatic](README.md#updates-are-automatic) lists the files
involved and how to switch it off.

A package from before 1.1.2 has none of this and stays at its version until
you install 1.1.2 or later once by hand.

Installing from a clone with `./install.sh` is its own thing again: that is a
copy, so `git pull && ./install.sh` is the upgrade.

**Do not mix the two.** `install.sh` puts the extension in your home
directory, the packages put it in `/usr/share`, and nautilus-python reads both
and registers what it finds in each. Two copies means **two Total Size
columns**. `install.sh` warns when it spots a packaged copy; the fix either
way is to remove one of them.

## 8. Version compatibility

The extension is not pinned to one extension ABI. It asks
GObject-Introspection which `libnautilus-extension` typelibs are installed and
uses the newest, so a future 4.2 or 5.0 needs no change here. Check yours:

```bash
nautilus --version
```

| Nautilus | Extension ABI | Status |
|---|---|---|
| 3.x – 42 | 3.0 | registration tested against the real library; no desktop |
| 43 – 48 | 4.0 | **fully tested** — developed against 46.4 |
| 49 – 50 | 4.1 | registration tested against the real library; no desktop |

"Registration tested" means the column is built, the interfaces subclassed and
`get_columns()` called against the genuine shared library from that release —
not that anyone has watched the column appear there. The
[README](README.md#gnome-version-support) says exactly what was and was not
covered, and `tests/` re-runs both checks.

Roughly: Fedora 41 is Nautilus 47, Fedora 42 is 48, Fedora 43 is 49; Ubuntu
24.04 is 46 and 22.04 is 42. The ABI column is the part that was verified —
treat the distribution mapping as a guide.

## Troubleshooting

### The column doesn't appear in the Visible Columns list

The extension didn't load. Turn on tracing and watch the journal:

```bash
touch ~/.config/show-folder-size-nautilus-debug
nautilus -q
journalctl --user -f
```

Python syntax errors, a missing `nautilus-python`, or a wrong
`gi.require_version` all surface there as a traceback. Don't pipe through
`grep show-folder-size` — tracebacks don't contain that string, so it hides exactly
what you're looking for. Delete the marker file when you're done.

Also confirm the file is in the right place and readable:

```bash
ls -l ~/.local/share/nautilus-python/extensions/show_folder_size.py
```

### Everything says `Calculating...` and never finishes

Fixed in v0.2.2 — upgrade if you're on anything older. If you see it on a
current version, turn on tracing as above: a completed measurement logs a
`measured <path> in <n>s` line, so you can tell "still working" from "the
result never arrived", and that distinction is what to report in an issue.

### The sizes have odd boxes or blank space in front of them

That would be the sort key showing through. Each value carries a fixed-width
key of zero-width characters so that clicking the header sorts by size; they
are checked against both Pango's zero-width list and HarfBuzz's
default-ignorable handling, and `tests/test_sort_key.py` measures that they
draw as nothing — but if your machine disagrees, turn it off:

```ini
# ~/.config/show-folder-size-nautilus.conf
numeric_sort=0
```

or use the *Sort by size when the header is clicked* switch in **Folder Size
Setup**. Then `nautilus -q`. The column goes back to sorting alphabetically.
Please open an issue with your distro, `nautilus --version` and your font —
that is a case nobody has seen yet.

### Sizes look wrong compared to `du`

Expected, within a small margin. This extension sums *apparent* file sizes and
ignores directory inodes, while `du` reports allocated blocks by default.
Compare against `du -sb --apparent-size` for a closer match.

### Uninstall

```bash
./install.sh --uninstall      # from the clone; also removes the tracker
nautilus -q
```

or, if you copied the file by hand,
`rm ~/.local/share/nautilus-python/extensions/show_folder_size.py`.

Since v0.3.0 there is also a cache to remove if you want it gone, since v0.6.0
a marker recording that the column was auto-enabled, and since v1.0.0 an
autostart override if you ever changed the login setting:

(If you installed a package, remove it with `sudo apt remove
show-folder-size-nautilus` or `sudo dnf remove show-folder-size-nautilus`
instead of deleting the file.)

```bash
rm -rf ~/.cache/show-folder-size-nautilus
rm -f  ~/.config/show-folder-size-nautilus.conf
rm -f  ~/.config/show-folder-size-nautilus-column-added
rm -f  ~/.config/autostart/io.github.doggylover314.ShowFolderSizeIndex.desktop
```

The cache directory holds the `index.lock` file too; removing the directory
takes it with it.

Removing the package leaves the column ticked in your own settings, because
that is a dconf value belonging to you rather than to the package. Untick
**Total Size** in Visible Columns, or:

```bash
gsettings reset org.gnome.nautilus.list-view default-visible-columns
```

`install.sh` also puts `/etc/sysctl.d/31-show-folder-size-nautilus.conf` there,
which lets more folders be watched. `./install.sh --uninstall` removes it, and
so do the packages with theirs. The old limit is back at the next start.

If you installed the `.deb`, `sudo apt purge show-folder-size-nautilus` also removes
`/etc/show-folder-size-nautilus.conf`; a plain `remove` leaves it in place.
