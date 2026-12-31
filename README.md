# show-folder-size-nautilus

A **"Total Size"** column for GNOME Files (Nautilus) that shows the *recursive*
size of a folder's contents — like `du -sh` — instead of Nautilus' built-in
"12 items" count. Files show their own size there too, so files and folders
sort together.

A small program, [the tracker](#at-login-the-tracker), reads your home folder and
local drives once after you log in and then follows every change, so sizes are
there at once and stay right while you watch. What it doesn't follow, such as
folders on other computers, is measured on background threads; the column reads
`Calculating...` until that is done.

> **Status: v1.2.0.** On Fedora KDE the same `.rpm` speeds up Dolphin's own
> folder sizes instead; see [KDE (Dolphin)](#kde-dolphin).
> Install the `.deb` or the `.rpm` by double-clicking it,
> run `nautilus -q`, and the column is there — it enables itself on first
> load. Measurement uses the same GIO call as Nautilus' Properties window, and
> sizes are formatted exactly like the built-in Size column. **Clicking the
> header sorts by size** — see [Sorting by size](#sorting-by-size).
> See [Known issues](#known-issues) before installing.

---

## Requirements

| | |
|---|---|
| Nautilus | 3.x – 51. The extension asks which `libnautilus-extension` ABI is installed (3.0, 4.0 or 4.1) and uses the newest, so it is not pinned to one |
| Package | `nautilus-python`, installed for you by the `.deb`, the `.rpm` and `install.sh`. By hand it is `python3-nautilus` on Debian, Ubuntu and openSUSE, `nautilus-python` on Fedora and Arch |
| Python | 3.8+, stdlib only |
| Dependencies | none beyond PyGObject, which nautilus-python already pulls in |
| Packaged for | Debian/Ubuntu (`.deb`) and Fedora (`.rpm`); any other distro by copying one file |

Only Nautilus 46 has been used as a desktop. On 3.0 and 4.1 the registration
path is tested against the real shared libraries but nobody has watched the
column appear — see [GNOME version support](#gnome-version-support) for
exactly what that covers.

## Install

Download the package for your system from the
[latest release](https://github.com/doggylover314/show-folder-size-nautilus/releases/latest)
and open it: the `.rpm` on Fedora, the `.deb` on Debian, Ubuntu, Mint and
Pop!\_OS. GNOME Software opens, you press Install, then:

```bash
nautilus -q   # closes open windows; next launch loads the extension
```

Or in a terminal, `sudo dnf install ./show-folder-size-nautilus-*.rpm` or
`sudo apt install ./show-folder-size-nautilus_*.deb`.

There is one package for each kind of processor. Most computers need `x86_64.rpm`
or `amd64.deb`; one with an ARM processor needs `aarch64.rpm` or `arm64.deb`.

Switch to **List View** and the column is already there. It enables itself the
first time the extension loads, once — untick it in **Visible Columns** and it
stays unticked.

### Updates are automatic

That download is the only one you make. The package also installs where its
updates come from, a repository definition and the key that signs it, so
later versions arrive with the rest of your system updates: `sudo dnf
upgrade`, `sudo apt upgrade`, or GNOME Software's update notifications. The
first time, your package manager shows the key's fingerprint and asks you to
trust it. Chrome and VS Code ship the same arrangement.

There is deliberately no updater inside this project. Nothing here checks the
network, and something that did would cost the "no network access" property
the audit notes are built around, plus a privileged helper to do the
installing. Your system already has a signed, unattended-capable update
mechanism, so this uses it.

| | Repository definition | Key |
|---|---|---|
| `.rpm` | `/etc/yum.repos.d/show-folder-size-nautilus.repo` | `/etc/pki/rpm-gpg/RPM-GPG-KEY-show-folder-size-nautilus` |
| `.deb` | `/etc/apt/sources.list.d/show-folder-size-nautilus.sources` | `/usr/share/keyrings/show-folder-size-nautilus.gpg` |

To stop updates coming from it, set `enabled=0` in the `.repo` file or
`Enabled: no` in the `.sources` file; both are config files, so the change
survives upgrades. The apt key is scoped to this repository alone with
`Signed-By`, so it is not trusted for anything else apt installs.

Packages from before 1.1.2 don't include any of this. Install 1.1.2 or later
once by hand and it takes over from there.

### Fedora Workstation

The `.rpm` installs the same files the `.deb` does — the extension, both
commands, the tracker, the menu entry and icon, the AppStream metainfo, the
gschema override that turns the column on, the `/etc/xdg/autostart` entry that
starts the tracker, and the
[higher limit for folder watches](#folder-watches).
Everything that is not packaging-format-specific lives in
`data/` and is shared by both builds, so they cannot drift apart.

Build one from a clone:

```bash
sudo dnf install rpm-build gcc      # once
./build-rpm.sh
sudo dnf install dist/show-folder-size-nautilus-*.x86_64.rpm
nautilus -q
```

Three things differ from the `.deb`, all of them in
[`fedora/show-folder-size-nautilus.spec`](fedora/show-folder-size-nautilus.spec)
with the reasoning next to them:

- **No debconf, so no question at install time.** The cache location ships as
  `%config(noreplace) /etc/show-folder-size-nautilus.conf` instead, which is
  the RPM way of saying "an admin's edit survives an upgrade". Everything
  else is in **Folder Size Setup**, same as on a double-click `.deb` install.
- **No `Conflicts: nautilus-total-size`.** That old name only ever existed as
  a `.deb`, so there is nothing on a Fedora machine to conflict with.
- **The `%post` scriptlets are belt and braces.** Fedora's own file triggers
  already rebuild the schema, desktop and icon caches. The recompile on
  *uninstall* is not redundant anywhere, though: without it the compiled
  schema cache keeps serving the override after the file is gone, and
  "Total Size" stays in every account's default column list.

> **What has actually been verified, precisely.** The package builds, its
> contents and dependencies are what they should be, `desktop-file-validate`
> passes both `.desktop` files and `appstreamcli validate` passes the
> metainfo. Fedora's own package names, paths and library directory were
> checked against the current `nautilus`, `nautilus-python`, `gtk4` and
> `libadwaita` spec files rather than guessed at. It has since been installed
> and used on a real Fedora Workstation, which is where the sorting and
> live-update bugs fixed in 1.1.1 were first noticed.
>
> Since 1.1.2 the `.rpm` keeps itself updated; see
> [Updates are automatic](#updates-are-automatic).

Or from a clone, on any distro:

```bash
git clone https://github.com/doggylover314/show-folder-size-nautilus.git
cd show-folder-size-nautilus
./install.sh
nautilus -q
```

`install.sh` installs `nautilus-python` if it is missing, then copies one file.
With a C compiler there (`gcc`), it also compiles the tracker into `~/.local/bin`
and starts it, now and at each login.
It never installs Nautilus itself: without Nautilus (on KDE, say) it stops
and says so.
It either finishes the job or stops with an error; it will not leave the
extension sitting on disk unable to load. It also raises the
[limit for folder watches](#folder-watches), which needs `sudo`; if that fails,
the column works anyway. `--skip-deps` copies the file and touches nothing else.

### Folder watches

Linux limits how many folders the programs of one user may watch for changes.
Ubuntu allows 65,536. The packages and `install.sh` raise that to 1,048,576 with
one file, `31-show-folder-size-nautilus.conf`, in `/usr/lib/sysctl.d` or
`/etc/sysctl.d`. A higher limit costs nothing by itself: about 1.3 kB of memory
goes to each folder that is really watched. It never lowers a limit that is
already higher. The tracker takes one watch for each folder, at most half of what
the limit allows and at most 2 % of memory, so other programs keep theirs.

To choose another number, which then wins over this one:

```bash
echo 'fs.inotify.max_user_watches = 200000' | sudo tee /etc/sysctl.d/99-local.conf
sudo sysctl --system
```

After uninstalling, the old limit is back at the next start.

Or the single file, with nothing else involved:

```bash
mkdir -p ~/.local/share/nautilus-python/extensions
curl -o ~/.local/share/nautilus-python/extensions/show_folder_size.py \
  https://raw.githubusercontent.com/doggylover314/show-folder-size-nautilus/main/show_folder_size.py
nautilus -q
```

That one really is just a copy, so `nautilus-python` has to be there already.

Full instructions, distro package names and troubleshooting:
**[INSTALL.md](INSTALL.md)**.

## KDE (Dolphin)

Dolphin can't take an extension column, but it already has its own recursive
folder sizes (**Configure Dolphin → View → Content Display → Folder size**).
This project measured Dolphin's method against its own and ours was faster,
so on Fedora KDE the package swaps in a Dolphin build that uses ours.

**Install:** download the same `.rpm` and open it, then run
`sudo dnf upgrade --refresh` and restart Dolphin. Discover should also offer
the Dolphin update with your other updates, but only dnf has been tested.
The update comes from this project's repository, which the `.rpm` adds;
it can't be part of the first install because that repository isn't there
yet when the file is opened.

**What changes in Dolphin.** The Size column shows each folder's total size
instead of an item count, with no depth limit.

| | Stock Dolphin | Patched |
|---|---|---|
| Folders measured at once | 1 | 4 |
| How each folder is walked | `fts` | `openat` + `fstatat`, as GIO does |
| Depth limit | 10 levels by default, 20 at most | none by default ("any depth" in settings) |
| Hidden files | left out unless shown | always counted; the size is what is on disk |
| After restarting Dolphin | everything counted again before any size shows | last known sizes shown at once, then re-checked |
| Default folder size display | item count | total size |

Measured on the same machine, same files, medians of 5 runs, with the files
already in memory (the disk cache could not be flushed in the test
environment, so a slow hard drive may gain less from 4 threads):

| | Stock Dolphin | Patched |
|---|---|---|
| `/usr/share`, 204 folders | 0.054 s | 0.024 s |
| 40 folders, 400,000 files | 0.630 s | 0.136 s |

Both gave identical totals. With its default settings, stock Dolphin
undercounted 7 of those 40 folders (8.5 MB missed) because of the depth limit.

**Safety rules, enforced by the packages themselves:**

- **Nothing from GNOME on KDE.** The `.rpm` asks for `nautilus-python` only
  if Nautilus is already installed (`Requires: (nautilus-python if
  nautilus)`), and the GTK libraries for the setup window the same way. On a
  KDE system without Nautilus it installs this package and nothing else.
  The `.deb` depends on `python3-nautilus | dolphin`, so apt is satisfied by
  Dolphin and installs nothing either. `install.sh` stops on a machine
  without Nautilus.
- **No patched Dolphin on GNOME.** The patched build declares `Conflicts:
  gnome-shell`, so on a GNOME desktop dnf keeps Fedora's Dolphin, even if
  Dolphin is installed there. (dnf mentions it skipped the update each time.)
- **The repository can only supply Dolphin.** Its section in the `.repo`
  file has `includepkgs=dolphin,dolphin-libs,dolphin-devel`.
- **Fedora's updates are never blocked.** The patched build is Fedora's own
  Dolphin with `.sfs1` added to its release, so it sorts just above the build
  it replaces. When Fedora updates Dolphin, Fedora's version is newer and
  installs as normal; a daily job rebuilds the patch on top of it and the
  patched one follows within about a day. If the patch ever stops applying,
  that job fails and nothing is published, so you stay on Fedora's Dolphin.

**Going back to stock Dolphin:** set `enabled=0` in the
`[show-folder-size-nautilus-dolphin]` section of
`/etc/yum.repos.d/show-folder-size-nautilus.repo`, then
`sudo dnf distro-sync dolphin dolphin-libs`. Removing the package also stops
patched updates, and Fedora's next Dolphin update replaces the patched one.

**Limits.** Fedora only: there is no patched Dolphin for Kubuntu or other
`.deb` systems, where the `.deb` leaves Dolphin as it is. The patch and its
build script are in [`dolphin/`](dolphin/). The patch is GPL-2.0-or-later,
like Dolphin, unlike the rest of this repository. It is written to be
submitted to KDE; see [`dolphin/UPSTREAM.md`](dolphin/UPSTREAM.md).

## Publishing a release

For maintainers; users never see any of this.

Bump `__version__`, push to `main`. The
[release workflow](.github/workflows/release.yml) runs the tests, builds the
packages for each kind of processor with the repository and public key inside
them, signs the `.rpm`s,
tags, creates the GitHub release, and publishes the signed apt and dnf
repositories to the `gh-pages` branch that GitHub Pages serves. The build
scripts refuse to run if the metainfo or the RPM spec disagrees with
`__version__`.

**Once, ever:** give the workflow a signing key.

```bash
gpg --list-secret-keys "show-folder-size-nautilus packages" >/dev/null 2>&1 ||
  gpg --batch --pinentry-mode loopback --passphrase '' --quick-generate-key \
    "show-folder-size-nautilus packages <doggylover314@users.noreply.github.com>" \
    default default never
gpg --armor --export-secret-keys "show-folder-size-nautilus packages" \
  | gh secret set SIGNING_KEY --repo doggylover314/show-folder-size-nautilus
gh workflow run release.yml --repo doggylover314/show-folder-size-nautilus
```

No passphrase, because CI signs unattended. The first command skips itself if
the key already exists, so running this twice can't make a second one.

Until the secret exists, a release run stops with an error rather than
shipping packages that can't update themselves.

**Keep a copy of that key.** Every installed copy trusts the key it shipped
with. Lose it and the next release fails every user's signature check.

## Folder Size Setup

The `.deb` installs a small window — **Folder Size Setup**, or
`show-folder-size-setup` — for the things that have to be configured as you,
in your session:

- where sizes are cached, or switching on-disk caching off entirely
- turning the Total Size column on and off, and whether its header sorts by
  size or alphabetically
- pre-indexing whole drives, with progress and a Stop button that keeps what
  it already measured
- whether the tracker starts at login, and which folders it follows

It exists because a `.deb` installed by double-clicking **cannot ask you
anything**: GNOME Software drives dpkg through PackageKit with a
non-interactive debconf frontend, so every question is silently answered with
its default. And `postinst` runs as root, while the cache lives in your home
directory — so indexing at install time could only ever have filled root's
cache with sizes nobody reads.

Installing in a terminal (`sudo apt install ./…deb`) does still ask where to
put the cache, and records the answer as the system-wide default in
`/etc/show-folder-size-nautilus.conf`.

## How it works

- `Nautilus.ColumnProvider` registers the column; `Nautilus.InfoProvider`
  fills in a value per file.
- Directory totals come from [the tracker](#at-login-the-tracker), which already
  knows them. The extension asks it over a Unix socket, never waits for it, and is
  told when a total on screen changes.
- Without it, or for folders it doesn't follow, they come from
  `Gio.File.measure_disk_usage()` — the same GIO call Nautilus' own Properties
  window uses — with `os.walk()` + `os.stat(follow_symlinks=False)` as a fallback.
  The points below are about that.
- Measurements run on a small fixed thread pool (4 workers), never on the GTK
  main thread. Results cross back in batches via `GLib.idle_add()` at
  `PRIORITY_DEFAULT`.
- Updates always return `COMPLETE`, never `IN_PROGRESS`; the finished
  measurement writes the number into the cell and reads it back, and only if
  it isn't there calls `invalidate_extension_info()` to make Nautilus ask
  again. See the header comment for why the async handle protocol isn't used.
- Sizes are formatted with `GLib.format_size()`, so they match the built-in
  Size column and follow your locale (base-10: 1 GiB reads as `1.1 GB`).
- Regular files show their own size, so that files and folders sort together.
  Links, devices and pipes stay blank.
- `≥ 1.2 GB` means part of the folder couldn't be read, so the real total may
  be larger — see [Correctness details](#correctness-details).
- Nothing is measured or watched while every window is in grid view, which has
  no columns — see [Grid view](#grid-view).
- Results are cached on disk keyed by `(path, directory mtime)`, so
  re-entering an unchanged folder is instant, including after a restart.
- Each value carries a fixed-width, zero-width sort key in front of the text,
  which is what makes the header sort by size — see
  [Sorting by size](#sorting-by-size).

### Correctness details

Everything here is what `Gio.File.measure_disk_usage()` does, because that is
what the Properties window shows, and a column that disagrees with Properties
about the same folder is worse than one that is merely approximate. The
`os.walk` fallback and `show-folder-size-index` were each brought into line
with it in v1.0.0 by measuring, not by assuming.

- **Symlinks are never descended into**, so there are no link loops and no
  tree is counted twice. Each link does contribute its own size, which is the
  length of the path it points at — typically tens of bytes.
- **Hard links are counted once per link**, not once per inode. A file with
  two names inside the tree contributes its size twice. `du` de-duplicates, so
  totals here can exceed it on trees that use hard links heavily. Before
  v1.0.0 the fallback and the indexer de-duplicated and GIO did not, so the
  same folder measured two different sizes depending on which path ran.
- **Apparent size, not allocated blocks** — totals differ slightly from `du`
  on sparse files. Directory inodes are not counted.
- **A total that is too low says so.** If the folder has another folder inside
  that you aren't allowed to open, its contents can't be counted, and the
  total reads `≥ 1.2 GB`. A file you can't *read* is still counted, because
  its size is public, and a file deleted during the measurement is simply no
  longer part of the folder; neither gets the mark. The Properties window
  shows the same number without one.

## Sorting by size

Click the **Total Size** header and the list sorts by size, biggest or
smallest first. Up to v1.0.0 it sorted the *text*, so `9.9 kB` came before
`1.2 GB` and the column was no use for the thing most people want it for.
This README called that unfixable. It was not; it needed a closer look at what
Nautilus actually does.

Nautilus has no sort-key hook for extension columns — that part was true, and
still is. What it has instead is this, in `nautilus_file_compare_for_sort_by_attribute_q`:

```c
/* it is a normal attribute, compare by strings */
...
result = strcmp (value_1, value_2);
```

and the cell draws the same string, unmodified:

```c
string = nautilus_file_get_string_attribute_q (file, self->attribute_q);
gtk_label_set_text (self->label, string);
```

Sort key and label are one string, and the comparison is on **bytes**, not a
locale collation. So each value now carries a fixed-width key in front of the
part you read, built from four characters that occupy no space when drawn:
U+2060 WORD JOINER, U+2061 FUNCTION APPLICATION, U+2062 INVISIBLE TIMES and
U+2063 INVISIBLE SEPARATOR. Four digits, two bits each, 32 of them — the whole
unsigned 64-bit range, so there is no folder big enough to sort wrongly.

The details worth knowing:

- **It is not a trick that might stop working.** `strcmp` is what the Nautilus
  source does in 3.36.3, 42.6, 46.0, 48.0, 50.2 and `main`, on both the GTK3
  tree-view path and the GTK4 column-view one. There is no version-conditional
  code for it, because there is no version that differs.
- **The characters were measured, not assumed.** All four are
  `Default_Ignorable_Code_Point`, which HarfBuzz hides, *and* they are in
  Pango's own `pango_is_zero_width()` list, which is what its fallback shaper
  uses when there is no font to shape with — so neither path can turn one into
  a visible box. `tests/test_sort_key.py` lays each one out through PangoCairo
  and asserts the ink and logical extents do not move. That test is how
  U+034F and U+FE00 were rejected: both are default-ignorable, both drew a
  dotted circle.
- **Non-directional and non-joining.** Most of the other zero-width characters
  Pango knows about are bidi controls or joiners. A bidi control in front of
  every cell is a good way to reorder somebody's right-to-left file list.
- **The cost is 96 bytes per folder** — three UTF-8 bytes times 32 — which is
  less than the path Nautilus is already holding for the same row. Files get
  an empty cell and no key at all.
- **Folders still being measured sort as zero**, so sorting descending fills
  in from the top as answers arrive rather than burying them under a screenful
  of `Calculating...`.
- **If it ever renders wrongly, turn it off**: the *Sort by size when the
  header is clicked* switch in **Folder Size Setup**, or `numeric_sort=0` in
  the config. The column then sorts alphabetically again, exactly as before.

## Is it safe? (what it writes)

Up to v0.2.2 this extension wrote nothing at all, and that claim was the
headline of this section. It is no longer true, and it is listed here in full
rather than quietly dropped. **Your folders are still only ever read.** What
gets written is configuration and cache, all of it inside your home directory,
all of it safe to delete:

| Written | When | Prevent it by |
|---|---|---|
| `~/.cache/show-folder-size-nautilus/sizes-NN.json` | after each measurement, batched | setting the cache directory empty |
| `~/.cache/show-folder-size-nautilus/index.lock` | while indexing (zero bytes) | not indexing, or no cache directory |
| `~/.config/show-folder-size-nautilus-column-added` | once, ever | creating the file yourself first |
| the dconf key `org.gnome.nautilus.list-view default-visible-columns` | once, ever, alongside the marker above | the same marker file |
| `~/.config/show-folder-size-nautilus.conf` | when you press Save in the setup window, or flip its sorting switch | not doing either |
| `~/.config/autostart/…ShowFolderSizeIndex.desktop` | only when you change the login setting | not changing it |
| `~/.config/environment.d/60-show-folder-size-nautilus.conf` | only if you switch on the session-environment option | leaving it off, which is the default |

The package itself also installs its update source when you install it: a
repository definition and signing key under `/etc`, listed in
[Updates are automatic](#updates-are-automatic). Those come from the package
manager at install time; the extension never writes them.

The cache is split across up to 100 shard files, each written atomically (temp
file + `os.replace`) so a crash cannot corrupt one, and each holding directory
paths, mtimes and byte counts, nothing else. Shards exist so that measuring a
few folders rewrites one small file rather than the whole cache, which at the
1,000,000-entry default would be 158 MB of pointless disk traffic, and real
SSD wear, every time.
A folder's contents are keyed to one shard, so browsing one directory dirties
one file. A shard is only created once something belongs in it. Note that emptying the cache directory disables the **cache** only; the
one-off column write is governed by its marker file, not by that setting. Do
both and the extension touches nothing.

Beyond that:

- **no** deletes, renames, chmod, or mkdir outside the cache directory
- **no** network use of any kind — no HTTP, no DNS, and the one socket is a Unix
  socket to the tracker, which only your own account can open
- **no** subprocesses in the extension — no `subprocess`, `os.system`, `popen`,
  `exec*`, `fork`. The login entry runs `show-folder-size-index --autostart`, which
  replaces itself with the tracker.
- **one** program that runs in the background, the tracker, since the version after
  1.2.0. Before that there was none, and this list said so. It only ever reads
  folder and file details, writes nothing, and
  [can be switched off](#at-login-the-tracker)
- imports limited to the standard library (`os`, `stat`, `sys`, `json`,
  `queue`, `socket`, `tempfile`, `threading`, `time`, `collections`; `fcntl` and
  `argparse` in the indexer) plus PyGObject. The tracker is written in C and
  needs nothing but the C library

Every one of these is restated in the header comment of
[`show_folder_size.py`](show_folder_size.py), so you can check the claim
against the code in one file before trusting it with your filesystem.

One honest caveat: CPython writes a `__pycache__/` bytecode directory next to
the extension when Nautilus imports it, exactly as it does for every Python
module. That's the interpreter, not this code, and it's safe to delete.

## Pre-indexing whole drives

Browsing measures folders on demand, which is fast but still shows
`Calculating...` the first time. `show-folder-size-index` walks drives up front and
fills the cache, so sizes are there from the first look:

```bash
show-folder-size-index                # lists your drives, asks which to index
show-folder-size-index --all          # every local drive, no prompt
show-folder-size-index ~/Videos       # just these paths
show-folder-size-index --list         # show what it would offer, do nothing
show-folder-size-index --all --dry-run   # measure and report, write nothing
show-folder-size-index --all --refresh   # only re-measure what changed
```

Then `nautilus -q` to pick up the new cache.

It walks each tree **bottom-up in a single pass**, so every directory in it
gets a size for the cost of reading the tree once. Measuring each directory
independently would be quadratic — a tree ten deep read ten times.

By default it does **not cross mount points**: indexing `/` stops at the edge
of the root filesystem and never descends into an external drive, `/proc`,
`/sys` or `/run`. Pass `--cross-mounts` to allow it. (Before v1.0.0 it walked
into all of them and then discarded the results, which cost the full reading
time and saved nothing.) Note that btrfs subvolumes and bind mounts report a
different device too, so the same boundary applies to them.

`--refresh` re-measures only directories whose mtime changed since the last
run, which on a barely-changed drive skips almost all of the work. The catch,
stated plainly: directory mtime does not move when an existing file is written
to in place, so a download growing inside an otherwise untouched folder is
invisible to a refresh. That is the same assumption the extension's own cache
key makes, which is why it also watches directories, but it is why a plain run
without the flag still measures everything.

Ctrl-C saves what it has already measured rather than discarding the work. The
cache is capped (`--max-entries`, or `max_entries=` in the config file,
default 1000000) keeping the **largest**
directories, since those are the ones worth not measuring again. Only one
indexer runs at a time, enforced with a lock file.

If you installed from the `.deb` it's on your `PATH`; from a clone, run
`./show-folder-size-index`.

## At login: the tracker

`show-folder-size-tracker` starts 30 seconds after you log in, at low priority. It
reads your home folder first, then every local drive, and after that the kernel
tells it about each change. So it knows every folder's size without reading
anything again, and the column shows it at once.

- **What it follows:** your home folder and all local drives, `/` last, and folders
  encrypted with gocryptfs or CryFS. A drive you plug in later is read when you
  first look at it. A drive that hangs doesn't hold up the others: each has its own
  small process.
- **What it doesn't:** folders on other computers (NFS, SMB, SSH). Nothing reports
  what another computer changes there. The column measures those, and measures them
  again every 30 seconds while they are on screen, or less often if that is slow.
- **What it costs:** 4.2 MB of memory on a test system with 40,000 folders and
  500,000 files on all drives, of which the home folder (6,900 folders) took 0.6.
  In addition, the kernel uses about 1.3 kB for each folder that is followed, 50 MB
  in that example, and never more than 2 % of memory. No processor time while
  nothing changes. If that is too much, leave `/` out: tick only the drives you want
  in **Folder Size Setup**.
- **On a computer that several people use,** each of them who logs in has their own.

Open **Folder Size Setup** to change it, for your account only: **Start at every
login** turns it off or on, and **Use the drives ticked above** makes it follow
just those. Or in `~/.config/show-folder-size-nautilus.conf`:

```ini
# colon-separated, like PATH; absent means the home folder and every local drive
autostart_dirs=/home/you:/mnt/data
# no tracker at all: measure folders, and index the home folder at login instead
tracker=0
```

What it knows right now, and about one folder:

```bash
show-folder-size-tracker --status
show-folder-size-tracker --ask ~/Downloads
```

Without the tracker, the login entry indexes the home folder as it did up to
1.2.0: in full the first time, then only what changed, and then it exits.

Switching it off writes `~/.config/autostart/…ShowFolderSizeIndex.desktop` with
`Hidden=true`. A user file replaces the system one of the same name, which is the
only way a normal user can override a file in `/etc`. Switching it back on deletes
that file, so a later package update to the entry still reaches you.

More about it, and how to talk to it: [`tracker/README.md`](tracker/README.md).

## Upgrading, and keeping the cache you already built

Upgrading is `apt upgrade` if you added the repository above, or installing a
newer `.deb` over the old one. Either way:

- Installing over **`nautilus-total-size`**, the name this project used up to
  0.4.0, removes it. Before v1.0.0 it did not: every file had been renamed in
  the 0.5.0 rename, so dpkg saw two unrelated packages, installed both, and
  Nautilus drew **two** Total Size columns.
- v1.0.0 changed what a cached byte count means, so it does not silently reuse
  a cache written by an older version. It is not thrown away either. Open
  **Folder Size Setup** and use **Import an older cache**:
  - it auto-detects caches on this machine, including ones left under the old
    `~/.cache/nautilus-total-size/` path and ones moved somewhere else by an
    older config file
  - or point it at any `sizes.json` yourself
  - importing merges the entries in and tells you if they came from a version
    whose totals read slightly low

Where the cache lives is recorded in your config the first time you open the
setup window, so an upgrade never has to guess. If you want that location
visible to everything in your session, including terminals, switch on **Also
set `SHOW_FOLDER_SIZE_CACHE` in the session** and log in again. Note that it
then takes precedence over the location in the window, which is why it is off
by default.

## Telling other people about it

- **Point them at the latest release.** Since 1.1.2 the downloaded `.rpm` or
  `.deb` keeps itself updated, so there is nothing else to explain.
- The `.deb` renders properly in GNOME Software (icon, description, screenshot
  metadata), so "download it and double-click" works for people who would
  rather not touch a terminal.
- Places this kind of thing belongs: r/gnome and r/linux, the GNOME Discourse
  "Extensions" area, Lobsters and Hacker News if you want a spike of traffic,
  and the Nautilus issue tracker threads where people ask for recursive folder
  sizes, which is where anyone searching will actually land.
- Add the GitHub topics `nautilus`, `gnome`, `nautilus-extension`,
  `file-manager` so the repository shows up in topic searches.
- Longer term, the two places that get it in front of people without them
  finding you first are a Launchpad PPA and Debian proper (`mentors.debian.net`
  and an ITP bug). Both are more work than a Pages repository; neither is
  worth doing until this has survived contact with a few strangers.

## Configuration

Where the cache lives, highest precedence first:

1. `SHOW_FOLDER_SIZE_CACHE` environment variable
2. `cache_dir=` in `~/.config/show-folder-size-nautilus.conf`
3. `cache_dir=` in `/etc/show-folder-size-nautilus.conf` (written by the `.deb`)
4. `$XDG_CACHE_HOME/show-folder-size-nautilus` — i.e. `~/.cache/show-folder-size-nautilus`

Setting any of them to an **empty value disables on-disk caching entirely**:

```ini
# ~/.config/show-folder-size-nautilus.conf
cache_dir=
```

The same two files also hold `autostart_dirs=` and `tracker=` — see
[At login: the tracker](#at-login-the-tracker) — and `numeric_sort=`,
where `0` turns off the sort key and puts the column back to sorting
alphabetically. Both files are plain
`key=value`; `#` starts a comment, the user file wins over `/etc`, and a key
that is absent is not the same as a key that is present and empty (absent
means "nobody chose", empty means "chose nothing").

## Filesystem monitoring

Sizes update while you watch. Drop a file into `Downloads/Project/assets/`
with Downloads open and the Project row changes almost at once — no
navigating away and back.

**With [the tracker](#at-login-the-tracker)** that works at any depth, in folders
of any size: it says so when a total changes, several times a second if need be.

**Without it, and for folders it doesn't follow,** this is what happens. Every
folder shown as a row is watched with `GFileMonitor`, and so is every
directory inside it, **if its whole tree has at most 32 directories**
(`DEEP_SCAN_LIMIT`). Small trees are where people are actively putting files;
a big tree is where one watch per directory would spend the inotify budget
fastest. Linux has no recursive watch, so this is the compromise: a big
folder is watched at its top level only, and a change further down it shows
up when the folder is next shown.

The folder you are *viewing* is watched too, so deleting files in a folder
you opened from the sidebar or a bookmark updates the totals of every folder
above it.

A cached size is never trusted for a whole session. The first time a folder
appears after Nautilus starts, its saved size is shown at once and
re-measured in the background; after that it is re-measured whenever it is
shown again more than 30 seconds later (longer for folders that are slow to
measure). So restarting Nautilus, going back to a folder, or `Ctrl+R` fixes
any total that went stale while nothing was watching.

When something changes, the total for that directory **and every ancestor**
is marked out of date, and any of them that is on screen is re-measured. The
old size stays in the cell until the new one arrives, rather than flipping to
`Calculating...` — which sorts as zero, so in a view sorted by Total Size it
used to send the row to the far end of the list and back on every update.

Re-measuring is throttled: at most once a second, and never more often than
four times as long as that folder last took to measure, so a long download
into a large folder cannot keep a worker permanently busy. That counts from
the folder's last measurement, so the first change after a quiet spell only
waits a tenth of a second, for others that come with it. Both sets of
watches are bounded (`MONITOR_LIMIT` 256 and `DEEP_WATCH_LIMIT` 512) and
evicted least-recently-used.

**Before 1.1.1 none of this reached the screen.** Changes were detected and
the stale total thrown away, but nothing told Nautilus, so the cell kept the
old number until you left the folder. Nautilus only asks an extension for a
value again when it thinks the file itself changed, and a file written inside
a folder never makes it think so.

### Grid view

Grid view has no columns, so while no window shows a list the extension does
nothing: no measuring, no watches. When you switch to list view, sizes that
are already known show at once and are checked again, and the others fill in
as they are measured.

Nautilus' setting only says which view was chosen *last*, in any window. So
the extension also counts who holds its column, which every list view does,
and a list in one window keeps updating while another shows a grid. If you
have put `total_size` under the icons yourself, in the `captions` setting,
grid view counts as a list, so the sizes there keep working. That was
checked in Nautilus 46.4. In Nautilus 42 and older it wasn't, so there the
extension keeps measuring in grid view as before.

### Why measuring used to be slow inside Nautilus

nautilus-python starts Python with `Py_Initialize()` and never releases the
GIL afterwards, in 4.0 and in Fedora's 4.1.0 alike. So Nautilus's main thread
holds it even while idle, and the threads that measure folders can only run
in the moments Nautilus happens to be executing Python. Inside a real
Nautilus 46.4, an **empty** folder took 10.11 seconds to measure; the same
folder takes 0.0013s from a plain Python process.

Since 1.1.1, while any measurement is outstanding, the extension sleeps for a
millisecond every 20ms on the main thread, and every 2ms while results keep
coming, which hands the GIL to whichever worker is waiting. The same empty folder now takes 0.02s. When the work
drains the timer stops: an idle Nautilus measured at 0 CPU ticks over 10
seconds. The real fix belongs in nautilus-python's C, where the GIL can be
released after start-up; from inside a Python module that is itself running
under the GIL, this is as close as it gets.

## Known issues

- **Nautilus' built-in "Size" column can't be hidden by an extension.** If
  you'd rather see only this column, untick **Size** yourself in Visible
  Columns.
- **Uninstalling leaves the column ticked.** Enabling it writes a dconf value
  that belongs to your account, not to the package, so `apt purge` cannot take
  it back. Untick it, or run
  `gsettings reset org.gnome.nautilus.list-view default-visible-columns`.
- **Sorting works by prefixing each cell with invisible characters**, because
  Nautilus offers extensions no other way to influence it — see
  [Sorting by size](#sorting-by-size). Everything the extension can check
  about that is checked, but if a font or toolkit somewhere does render them,
  the switch in **Folder Size Setup** turns it off.
- **Without the tracker, changes deep inside a big folder are only caught at its
  top level.** Folders with at most 32 directories are watched all the way down; bigger
  ones are not, to save the inotify budget. See
  [Filesystem monitoring](#filesystem-monitoring). They are picked up when
  the folder is next shown, or on `Ctrl+R`.
- **Sorting can leave the list scrolled a few rows down.** Click any column
  header, built-in ones included, and Nautilus keeps its invisibly focused
  row in view, which is the first row of the *previous* order. It happens
  with this extension uninstalled too, and it's
  [Nautilus #2804](https://gitlab.gnome.org/GNOME/nautilus/-/issues/2804),
  open since 2023 and still reproducible on Nautilus 50.1. Scroll up after
  sorting.
- **Live measurement crosses mount points**, so a folder containing a mounted
  volume includes that volume's contents. This is the column, not the indexer:
  `show-folder-size-index` stops at mount boundaries unless told otherwise, so
  the two can disagree about a folder with a mount inside it.
- **A drive can't be unmounted in a terminal while the tracker reads it for the
  first time**: `umount` says "target is busy". A drive you plug in after logging in
  is only read once you look at it in Files, so a backup script that mounts and
  unmounts one isn't affected, and ejecting it in Files makes the tracker let go
  first. Otherwise try again when it has been read, or run `pkill show-folder-siz`
  to stop the tracker until your next login.
- **Hard-linked files count once per link**, so totals can exceed `du` — see
  [Correctness details](#correctness-details) for why that is deliberate.
- **A file that is being written shows its new size when the program closes
  it**, not while it grows. Nautilus' own Size column does the same.
- Only local `file://` paths are measured; other URI schemes get a blank cell
  instead of a very slow recursive walk over the network.

## GNOME version support

There are three libnautilus-extension ABIs in the wild. The extension asks
GObject-Introspection which ones are installed and uses the newest, so it is
not pinned to any of them:

| Nautilus | Extension ABI | Shared library | Status |
|---|---|---|---|
| 3.x – 42 | 3.0 | `libnautilus-extension.so.1` | Registration tested, desktop untested |
| 43 – 48 | 4.0 | `libnautilus-extension.so.4` | **Fully tested** — developed against 46.4 |
| 49 – 50 | 4.1 | `libnautilus-extension.so.4` | Registration tested, desktop untested |
| 51 | 4.1 | `libnautilus-extension.so.4` | **Tested** — Nautilus 51.2 on Fedora 45: column, sizes and sorting checked on screen |

**What was actually verified, precisely.** Two things, and it is worth keeping
them apart:

1. Every Nautilus symbol this extension uses was checked against the `.gir`
   shipped by the Nautilus builds themselves for 3.36, 42.6, 46.0, 48.0, 49.0
   and 50.2.2. All are present with identical signatures in all six. That is
   why there is no version-conditional code: there is no difference to
   condition on.
2. The registration path was then *executed* against the real
   `libnautilus-extension.so.1` and `.so.4` from Nautilus 42.6 and 50.2.2 —
   building the column with the same arguments, setting the same property,
   subclassing the same two interfaces, instantiating the provider, and
   calling `get_columns()`. Everything passed on both.

**What it does not mean.** Neither of those is a running file manager.
Nautilus 46.4 has been used as a desktop, and Nautilus 51.2 was run in a
Fedora 45 system (installed from the `.rpm` with dnf, sizes and sorting
checked on screen), but nobody has yet *watched the column appear* on a 3.0
machine or on Nautilus 49–50. Measurement, caching and delivery are
version-independent code and are exercised on every run here, but "the
provider registers without error" is a weaker claim than "it works", and the
table says so. If you are on one of those releases, a report either way is
genuinely useful — please include `nautilus --version` and any stderr.

Both checks are in [`tests/`](tests/) and you can re-run them yourself:

```bash
tests/fetch-abi-fixtures.sh   # once; downloads and extracts, installs nothing
tests/run-tests.sh
```

Roughly, Nautilus 42 is GNOME 42 (Ubuntu 22.04 LTS), 46 is GNOME 46
(Ubuntu 24.04 LTS), and 3.36 is GNOME 3.36 (Ubuntu 20.04 LTS); the Nautilus
number has tracked the GNOME number since GNOME 40. The distribution mapping
is offered as a rough guide — the ABI column is the part that was verified.

A future 4.2 or 5.0 needs no change here: it is picked up automatically if its
API is compatible. If it is not, the extension declines to load rather than
half-working, and the reason lands in the journal.

## Debugging

Create the marker file and watch the journal:

```bash
touch ~/.config/show-folder-size-nautilus-debug
nautilus -q
journalctl --user -f | grep show-folder-size
```

Note that `grep show-folder-size` also hides Python tracebacks, which don't contain
that string. If something stops working entirely, drop the grep.

Each queued folder, each completed measurement (with timing) and any Python
import error is logged.

The `SHOW_FOLDER_SIZE_DEBUG=1` environment variable also works, but it's
unreliable in practice: nautilus is D-Bus activated, so
`SHOW_FOLDER_SIZE_DEBUG=1 nautilus` usually just hands your request to a
nautilus that is already running with a different environment, and the
variable never arrives. The marker file survives however nautilus is started.
Delete it when you're done.

## Roadmap

- [x] Fix folders stuck on `Calculating...`
- [x] Match the desktop's own size formatting
- [x] Persistent on-disk cache surviving restarts
- [x] Filesystem monitoring (`GFileMonitor`) to invalidate on deep changes
- [x] Optional pre-indexing of selected drives
- [x] Working double-click install, with an icon and description
- [x] Column enabled automatically on first run
- [x] Setup window for cache location and drive indexing
- [x] Indexing at login, full once and incremental after, off-switch per user
- [x] Following changes on all local drives instead of measuring again
- [x] Clicking the header sorts by size, not by text
- [x] An `.rpm` for Fedora Workstation, built from the same files as the `.deb`
- [ ] Verified GNOME 47+ support
- [ ] Someone running the `.rpm` on a real Fedora Workstation

## License

MIT — see [LICENSE](LICENSE).
