# The tracker

`show-folder-size-tracker` knows how large every folder is. It reads the home
folder and the local drives once, is told by the kernel about every change after
that (inotify), and keeps the totals right. The Total Size column asks it
instead of measuring.

It reads folders and file details, never what is in a file. It writes nothing
and has no network access. Only the user it runs as can talk to it.

- `tracker.c`: follows one drive
- `drives.c`: a part of `tracker.c`, runs one process for each drive and adds up
- `build.sh`: compiles both; needs a C compiler and nothing else
- `test_drives.py`: tests with real mounts; needs root

## Running it

The packages start it at login, through `show-folder-size-index --autostart`:

```bash
show-folder-size-tracker --drives ~ --background --recheck 0
```

| Option | |
|---|---|
| `--drives [FOLDER...]` | follow these folders, and every local drive that is mounted now or later |
| `--only FOLDER...` | follow these folders and the drives inside them |
| `FOLDER` | follow this one alone, on its own drive, in a single process |
| `--without PATH` | leave this out; can be given several times |
| `--background` | low priority for the processor and the disk |
| `--max-watches N` | watch at most this many folders. The default is half of what the system allows one user, and at most 2 % of memory |
| `--recheck SECONDS` | how often to read folders again that could not be watched; 0 is never |
| `--socket PATH` | listen here instead of at `$XDG_RUNTIME_DIR/show-folder-size.sock` |
| `--status`, `--ask FOLDER` | ask the one that is running |

## What it follows

The folders that are named come first, then every drive with a local file system:
ext2/3/4, Btrfs, XFS, F2FS, ZFS, bcachefs, NTFS, exFAT, FAT, HFS+, UDF, JFS and
some others, and folders encrypted with gocryptfs or CryFS. `/` is last.

A drive that is mounted later is not touched until somebody asks about a folder on
it, or about one that contains it. Then it is read and followed too.

**Not** followed, and named in every answer that would need them:

- **Folders on other computers** (NFS, SMB, SSH). The kernel does not report what
  another computer changes there.
- What shows a part of a drive a second time (bind mounts), and what this user
  may not read.
- `tmpfs`, `/proc`, `/sys` and the like, unless they are named.

The column measures those itself. While a folder on another computer is on
screen, it is measured again every 30 seconds, or less often if that is slow.

## When it is wrong, or does not know

- **Hard links.** A write is reported for the name that was used. The other names
  are found by their inode number. A total can stay wrong if one of the names is
  outside of what is followed, or if a program goes on writing to a file whose
  name was deleted.
- **More folders than watches.** Those nearest the top are followed. The rest, and
  what is above them, is answered with `not followed`, and the column measures it.
- **Lost events.** If more than the kernel can keep arrive at once, everything is
  read again.
- **Unmounting a drive while it is being read for the first time** fails with
  "target is busy". The column asks for it to be let go when it is ejected in Files.
  After the first read nothing is held open.

## Talking to it

A Unix socket. One JSON object per line, both ways.

| Request | Answer |
|---|---|
| `{"ask": "total", "path": P}` | `path`, `bytes`, `status`, `partial`, `scanning`, `other disks` |
| `{"ask": "watch", "path": P}` | the same at once, and again on every change, with `"watching": true` |
| `{"ask": "forget", "path": P}` | none; ends a `watch` |
| `{"ask": "release", "path": P}` | `released`: true if a drive was let go, until somebody asks about it again, and for 30 seconds at least |
| `{"ask": "status"}` | how many folders, files and watches, and `drives` with each one's own. `waiting`: nobody has asked about that one yet |
| `{"ask": "totals", "path": P}` | every folder from there down; only without `--drives` and `--only` |

- `status` to a `total` is `exact`, `partial`, `not followed` or `catching up`. The
  last means that something has not been read or looked at yet.
- `status` to a `watch` is `live`, `scanning`, `not followed` or `unknown`.
- `partial` means that something could not be read, so there is more than `bytes`.
- `other disks` lists what is mounted in the folder and not in `bytes`.

Bytes in a path that are not UTF-8 are written like Python's `surrogateescape`.

## Tests

```bash
./build.sh /tmp/tracker
sudo python3 test_drives.py /tmp/tracker            # drives, really mounted
python3 ../tests/test_tracker_column.py             # with the column
cd ../prototype/home-tracker
python3 check_any.py /tmp/tracker                   # one drive, 102 checks
python3 stress.py /tmp/tracker                      # random changes, all totals
```

[`prototype/`](../prototype) holds the versions this was made from, with their
measurements.
