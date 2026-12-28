#!/usr/bin/env python3
"""The cache files and the sort key: did making them faster change anything?

sort_key(), shard_for(), save_cache() and load_cache() were rewritten for
speed, and a mistake in any of them is quiet.  An entry written to the wrong
shard comes back once and is then never updated; a row that is read slightly
differently is a wrong size on screen.  So the straightforward versions they
replaced are kept here, word for word where it matters, and both are run on
the same input: same keys, same shard, same bytes on disk, same entries read
back.

Needs no network and no fixtures; Nautilus is stubbed and the cache lives in a
temporary directory.

Run directly, or via tests/run-tests.sh.  Exits non-zero on failure.
"""
import json
import os
import random
import shutil
import sys
import tempfile
import zlib
from collections import OrderedDict

fails = []


def check(label, got, want):
    ok = got == want
    print("  %-58s %s" % (label, "PASS" if ok else "FAIL"))
    if not ok:
        fails.append("%s: wanted %.300r, got %.300r" % (label, want, got))


# Before the import: the module settles on its cache directory as it loads.
CACHE = tempfile.mkdtemp(prefix="sfs-test-cache-")
os.environ["SHOW_FOLDER_SIZE_CACHE"] = CACHE

try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from nautilus_stub import load_extension
    m = load_extension()
except Exception as exc:
    shutil.rmtree(CACHE, ignore_errors=True)
    print("SKIP: cannot import the extension here: %r" % (exc,))
    print("      (needs PyGObject; nautilus itself is not required)")
    sys.exit(0)


# --- the versions these replaced --------------------------------------------

def old_sort_key(num_bytes):
    value = max(0, min(int(num_bytes), m.SORT_KEY_MAX))
    digits = []
    for _ in range(m.SORT_KEY_DIGITS):
        digits.append(m.SORT_DIGITS[value & 3])
        value >>= 2
    digits.reverse()
    return "".join(digits)


def old_shard_for(path):
    parent = os.path.dirname(path) or path
    return zlib.crc32(parent.encode("utf-8", "surrogateescape")) % 100


def old_files(entries):
    """{file name: bytes} that saving `entries` used to leave behind."""
    pairs = entries.items() if hasattr(entries, "items") else entries
    buckets = {}
    for path, (mtime, size) in pairs:
        buckets.setdefault(old_shard_for(path), {})[path] = [mtime, size]
    return {"sizes-%02d.json" % index:
            old_json({"format": m.CACHE_FORMAT, "entries": bucket})
            for index, bucket in buckets.items()}


def old_json(payload):
    with tempfile.TemporaryFile("w+", encoding="utf-8") as handle:
        json.dump(payload, handle)
        handle.seek(0)
        return handle.read().encode("utf-8")


def old_read_cache_file(path):
    entries = OrderedDict()
    if not path:
        return None, entries
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return None, entries
    if not isinstance(raw, dict) or "format" not in raw:
        return None, entries
    for key, value in (raw.get("entries") or {}).items():
        try:
            mtime_ns, num_bytes = value
            entries[str(key)] = (int(mtime_ns), int(num_bytes))
        except (TypeError, ValueError):
            continue
    return raw.get("format"), entries


def old_load_cache():
    entries = OrderedDict()
    for name in ["sizes.json"] + ["sizes-%02d.json" % i for i in range(100)]:
        version, found = old_read_cache_file(os.path.join(CACHE, name))
        if version == m.CACHE_FORMAT:
            entries.update(found)
    return entries


# --- helpers ----------------------------------------------------------------

def outcome(function, *args):
    """What a call returned, or the type of what it raised."""
    try:
        return function(*args)
    except Exception as exc:
        return type(exc)


def on_disk():
    found = {}
    for name in os.listdir(CACHE):
        with open(os.path.join(CACHE, name), "rb") as handle:
            found[name] = handle.read()
    return found


def empty_cache():
    for name in os.listdir(CACHE):
        os.unlink(os.path.join(CACHE, name))


def put(name, text):
    with open(os.path.join(CACHE, name), "w", encoding="utf-8") as handle:
        handle.write(text)


def exact(entries):
    """Entries with order and types included, which == would let slide."""
    return [(key, type(value), [(type(n), n) for n in value])
            for key, value in entries.items()]


rng = random.Random(20260101)


# --- 1. the sort key --------------------------------------------------------
print("sort key, against the digit by digit version:")

edges = [0, -1, -(10 ** 30), 1 << 70, 10 ** 30]
for bit in range(66):
    edges += [(1 << bit) - 1, 1 << bit, (1 << bit) + 1]
check("every power of two and its neighbours, and out of range",
      [m.sort_key(n) for n in edges], [old_sort_key(n) for n in edges])

values = [rng.randrange(1 << rng.randrange(1, 67)) for _ in range(20000)]
check("20,000 random values",
      [m.sort_key(n) for n in values], [old_sort_key(n) for n in values])

odd = [True, False, 3.99, -0.5, 1e30, "12", " 7 ", b"8",
       "x", None, [], float("nan"), float("inf")]
check("things that are not ints convert, or fail, the same way",
      [outcome(m.sort_key, v) for v in odd],
      [outcome(old_sort_key, v) for v in odd])


# --- 2. which shard ---------------------------------------------------------
print("\nshard choice:")

TRICKY = ["/", "//", "///", "", "a", "/a", "//a", "///a", "a/", "/a/", "/a//",
          "a/b", "a//b", "/a/b", "/a//b", "//a/b", "//a//b//c", "/a/b/",
          "/a/c", "/a/b/c", "/a/b//c", ".", "..", "/a/../b", " ", "/ ",
          "/a b/c", "/\u00e9t\u00e9/\u65e5\u672c", "/e\u0301/x",
          "/\U0001f4c1/x",
          "/a\nb/c", "\udcff", "/\udcff", "/tmp/\udcff\udcfe/x",
          "/tmp/\udcff\udcfe/y",
          b"/srv/caf\xe9/r\xe9sum\xe9".decode("utf-8", "surrogateescape")]

check("shard_for() agrees on %d awkward paths" % len(TRICKY),
      [m.shard_for(p) for p in TRICKY], [old_shard_for(p) for p in TRICKY])

awkward = OrderedDict((p, (i, i * 10)) for i, p in enumerate(TRICKY))


def saved_as(entries, **kwargs):
    empty_cache()
    if not m.save_cache(entries, **kwargs):
        return "save_cache() failed"
    return on_disk()


check("save_cache() agrees, each path on its own",
      [saved_as({p: v}) for p, v in awkward.items()],
      [old_files({p: v}) for p, v in awkward.items()])
check("and all of them together", saved_as(awkward), old_files(awkward))

backwards = OrderedDict(reversed(list(awkward.items())))
check("and in the opposite order", saved_as(backwards), old_files(backwards))

memo_limit = m.SHARD_MEMO_LIMIT
m.SHARD_MEMO_LIMIT = 2
check("and when it can remember only two parents",
      saved_as(awkward), old_files(awkward))
m.SHARD_MEMO_LIMIT = memo_limit


# --- 3. the bytes on disk ---------------------------------------------------
print("\nfiles, byte for byte:")

NAMES = ["leaf%d", 'quo"te%d', "back\\slash%d", "\u00e9%d", "\udcff%d",
         "\U0001f4c1 %d", "tab\t%d"]


def tree(count, siblings=12):
    return OrderedDict(
        ("/home/user/dir%d/%s" % (i // siblings, NAMES[i % len(NAMES)] % i),
         (1700000000000000000 + i, rng.randrange(-1, 1 << 40)))
        for i in range(count))


many = tree(8000)
check("8,000 folders across every shard", saved_as(many), old_files(many))
check("the same as a list of pairs",
      saved_as(list(many.items())), old_files(many))
check("the same as a generator of pairs",
      saved_as(pair for pair in many.items()), old_files(many))

lists = {path: list(value) for path, value in many.items()}
check("the same with lists for values", saved_as(lists), old_files(many))

step = m.JSON_CHUNK_ROWS
for count in (1, step - 1, step, step + 1, 2 * step, 2 * step + 1):
    one = tree(count, siblings=count)
    check("%d rows in one shard" % count, saved_as(one), old_files(one))

sizes = [len(piece) for piece in m._json_pieces(
    {"format": 2, "entries": tree(3 * step, siblings=3 * step)})]
check("a big shard really is encoded in pieces", len(sizes) >= 4, True)

odd_values = {"/v/float": (1.5, 2.0), "/v/none": (None, True),
              "/v/huge": (-1, 1 << 70)}
check("values that are not ints are written the same way",
      saved_as(odd_values), old_files(odd_values))

rows = {str(i): [i, i] for i in range(step + 5)}
PAYLOADS = [{"entries": rows, "format": 2}, {"format": 2, "entries": {}},
            {"entries": rows}, {"format": 2}, {}, [1, 2], None,
            {"format": 2, "entries": list(rows)}]
check("a payload of any other shape is plain json.dump() too",
      ["".join(m._json_pieces(p)).encode("utf-8") for p in PAYLOADS],
      [old_json(p) for p in PAYLOADS])


# --- 4. reading it back -----------------------------------------------------
print("\nreading:")

for label, entries in (("8,000 folders", many),
                       ("the awkward paths", awkward)):
    saved_as(entries)
    loaded = m.load_cache()
    check("%s survive a round trip" % label, dict(loaded), dict(entries))
    check("  ... in the order and types they used to load in",
          exact(loaded), exact(old_load_cache()))
check("load_cache() returns an OrderedDict", type(loaded), OrderedDict)

ROWS = {
    "/good": [1, 2], "/negative": [5, -1], "/zero": [0, 0],
    "/huge": [1 << 70, 1 << 80], "/floats": [1.9, 2.9], "/text": ["3", " 4 "],
    "/bools": [True, False], "/half": [1, 2.5], "/none": [None, 1],
    "/one": [1], "/three": [1, 2, 3], "/empty": [], "/null": None,
    "/number": 7, "/pair of letters": "ab", "/pair of digits": "12",
    "/object": {"1": 0, "2": 0}, "/bad object": {"a": 0, "b": 0},
    "/nested": [[1], 2], "": [8, 9], "/last": [3, 4],
}
FILES = {
    "malformed rows": json.dumps({"format": 2, "entries": ROWS}),
    "a row that appears twice":
        '{"format": 2, "entries": {"/a": [1, 2], "/b": [3, 4], "/a": [5, 6]}}',
    "another format": json.dumps({"format": 1, "entries": ROWS}),
    "a null format": json.dumps({"format": None, "entries": ROWS}),
    "no format": json.dumps({"entries": ROWS}),
    "no entries": '{"format": 2}',
    "null entries": '{"format": 2, "entries": null}',
    "a list": "[1, 2]",
    "a truncated file": '{"format": 2, "entries": {"/a": [1',
    "an empty file": "",
}


def both_ways(result):
    version, entries = result
    return version, type(entries), exact(entries)


empty_cache()
for label, text in FILES.items():
    put("sizes-05.json", text)
    path = os.path.join(CACHE, "sizes-05.json")
    check("read_cache_file() on %s" % label,
          both_ways(m.read_cache_file(path)),
          both_ways(old_read_cache_file(path)))
    check("  ... and load_cache()",
          exact(m.load_cache()), exact(old_load_cache()))
for label, path in (("a missing file", os.path.join(CACHE, "nope.json")),
                    ("a directory", CACHE), ("no path", ""), ("None", None)):
    check("read_cache_file() on %s" % label,
          both_ways(m.read_cache_file(path)),
          both_ways(old_read_cache_file(path)))

empty_cache()
put("sizes.json", '{"format": 2, "entries": {"/a": [1, 1], "/b": [1, 1]}}')
put("sizes-07.json", '{"format": 2, "entries": {"/c": [2, 2], "/a": [2, 2]}}')
put("sizes-08.json", "not json")
check("a shard wins over the pre-shard file, a damaged one costs only itself",
      list(m.load_cache().items()),
      [("/a", (2, 2)), ("/b", (1, 1)), ("/c", (2, 2))])


# --- 5. which files a save touches ------------------------------------------
print("\nwhat a save touches:")


def stamps():
    # os.replace() brings in a new inode, so a rewritten file shows up even
    # when its contents are the same.
    return {name: os.stat(os.path.join(CACHE, name)).st_ino
            for name in os.listdir(CACHE)}


saved_as(many)
before, before_bytes = stamps(), on_disk()
for name in before:             # hold the old inodes, or they may be reused
    os.link(os.path.join(CACHE, name), os.path.join(CACHE, "keep-" + name))
wanted = {m.shard_for(p) for p in list(many)[:30]}
changed = OrderedDict((p, (t + 1, s)) for p, (t, s) in many.items())
check("saving %d shards succeeds" % len(wanted),
      m.save_cache(list(changed.items()), shards=wanted), True)
after = {n: i for n, i in stamps().items() if not n.startswith("keep-")}
names = {m.SHARD_TEMPLATE % index for index in wanted}
check("only those files were rewritten",
      {name for name in after if after[name] != before.get(name)}, names)
new_bytes = old_files(changed)
check("they hold the new values, the others the old ones",
      {n: b for n, b in on_disk().items() if not n.startswith("keep-")},
      {n: new_bytes[n] if n in names else before_bytes[n] for n in before})

saved_as(many)
gone = m.shard_for(next(iter(many)))
rest = [(p, v) for p, v in many.items() if m.shard_for(p) != gone]
m.save_cache(rest, shards={gone})
check("a shard with nothing left in it is removed",
      set(old_files(many)) - set(on_disk()), {m.SHARD_TEMPLATE % gone})

put("sizes.json", '{"format": 2, "entries": {}}')
m.save_cache(rest, shards={m.shard_for(rest[0][0])})
check("a partial save leaves the pre-shard file",
      "sizes.json" in on_disk(), True)
m.save_cache(rest)
check("a full save retires it", on_disk(), old_files(rest))


# --- 6. when it goes wrong --------------------------------------------------
print("\nfailures:")

big = tree(step + 10, siblings=step + 10)
saved_as(big)
good = on_disk()
broken = OrderedDict(big)
broken[next(reversed(big))] = (object(), 1)     # in the second piece
check("a value JSON cannot hold: reported, not raised",
      m.save_cache(broken), False)
check("  ... the old file is intact and no temporary one is left",
      on_disk(), good)

m.CACHE_DIR = ""
check("with the cache switched off nothing is saved or loaded",
      (m.save_cache(big), m.load_cache()), (False, OrderedDict()))
m.CACHE_DIR = CACHE

shutil.rmtree(CACHE, ignore_errors=True)

print("\n%d failure(s)" % len(fails))
for line in fails:
    print("  " + line)
sys.exit(1 if fails else 0)
